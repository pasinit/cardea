"""Claims on artifacts (ADR-044): paths, branches, changes and free names.

Record claims (ADR-034) stop two agents taking one work item; these stop two work items
building one artifact. The lifecycle is the same, with a key in place of a record: the holder
is the calling principal, not the run; the claim lasts a lease; each acquisition of a key
increments its epoch, the fencing token; and a lapsed or taken-back claim fences its holder.

The four built-in operations are in-process, receipted by the shared invocation core:

- `claims.acquire` takes a key, or renews the caller's own live claim of it, in one
  `BEGIN IMMEDIATE` transaction, so of several concurrent conflicting claims exactly one
  succeeds. A lapsed conflicting claim is swept first.
- `claims.release` gives back a claim the caller holds at the epoch it names.
- `claims.list` shows the live claims that overlap a key, or all of them, paged.
- `claims.force_release` takes a claim back, as the namespace's supervisor.

Two keys of one repository and kind conflict when one equals the other or, for paths, lies
inside its subtree (`artifact_keys`). Claims of one principal never conflict with each other.
A repository's claims are host-wide: its alias comes from the host's one registry, shared by
every namespace, so a path, branch or change is held once whoever's namespace holds it. A name
belongs to its holder's namespace. A claim's `namespace` is its holder's, and bounds who may
force-release it.

Every acquisition, release and expiry is a `cardea.artifact.*` journal event in the change's
transaction. A claim is checked where content leaves the workspace: `gate` reads the claims
live when a call is dispatched, for a descriptor's `claims` field. Claims are renewed by an
attempt start of the holder's run and by re-acquiring, and by nothing else.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import jsonpointer  # type: ignore[import-untyped]  # ships no type information
import rfc8785
import sqlalchemy as sa
from pydantic import JsonValue

from cardea.service import artifact_keys, repositories
from cardea.service.artifact_keys import KeyRefused
from cardea.service.database import Database, Fault, borrow
from cardea.service.models import now
from cardea.service.operations import (
    ClaimsGate,
    Handler,
    OperationContext,
    OperationDescriptor,
    OperationRejected,
    Reconciler,
    Reconciliation,
)
from cardea.service.policy import Policy
from cardea.service.records import ATTEMPT_RENEWAL_MARGIN_SECONDS, check_may_claim, stamp

ACQUIRE, RELEASE, LIST, FORCE_RELEASE = (
    "claims.acquire",
    "claims.release",
    "claims.list",
    "claims.force_release",
)
WRITES = frozenset({ACQUIRE, RELEASE, FORCE_RELEASE})
DEFAULT_LEASE_SECONDS = 4 * 3600
MIN_LEASE_SECONDS = 300
MAX_LEASE_SECONDS = 7 * 24 * 3600
# Live claims one principal may hold at once, all kinds together.
MAX_PER_HOLDER = 16
# Bounded work per tick; the next tick continues.
SWEEP_LIMIT = 256
MAX_NOTE = 256
DEFAULT_PAGE = 50
MAX_PAGE = 100
# A page of claims stays well inside the 64 KiB receipt document.
PAGE_BYTES = 40000
# Rows one list call looks at before it hands back a cursor.
SCAN_LIMIT = 2000
# Live path claims one gated call may be handed; more fails the call instead of truncating.
MAX_GATE_CLAIMS = 2048
CLAIM_ID = r"^ac-[0-9a-f]{32}$"


def _whole(value: object) -> int:
    """A number the schema calls an integer, as an `int`. JSON Schema accepts `3600.0` as an
    integer, so an exactly whole float is that integer; anything else is refused."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or (isinstance(value, float) and not value.is_integer())
    ):
        raise OperationRejected("A number argument must be a whole number", "invalid_arguments")
    return int(value)


def _lapsed(row: sa.RowMapping, at: datetime) -> bool:
    return str(row["lease_expires_at"]) <= stamp(at)


def claim_context(claim_id: str, epoch: int) -> str:
    """The ADR-026 idempotency context for effects taken under one claim epoch."""
    return f"{claim_id}.{epoch}"


def view(row: sa.RowMapping) -> dict[str, JsonValue]:
    """A claim as a caller sees it."""
    claim: dict[str, JsonValue] = {
        "claim_id": row["claim_id"],
        "namespace": row["namespace"],
        "repository": row["repository"],
        "kind": row["kind"],
        "key": row["key"],
        "holder": row["holder"],
        "epoch": row["epoch"],
        "expires_at": row["lease_expires_at"],
        "created_at": row["created_at"],
        "idempotency_context": claim_context(str(row["claim_id"]), int(row["epoch"])),
    }
    if row["note"]:
        claim["note"] = row["note"]
    if row["released_at"]:
        claim["released_at"] = row["released_at"]
        claim["release_reason"] = row["release_reason"]
    return claim


def subject(row: sa.RowMapping) -> str:
    """The event subject: `<repository>/<kind>/<key>`, or `<namespace>/name/<key>`."""
    if row["repository"]:
        return f"{row['repository']}/{row['kind']}/{row['key']}"
    return f"{row['namespace']}/name/{row['key']}"


def journal(
    conn: sa.Connection,
    row: sa.RowMapping,
    kind: str,
    producer: str,
    task_id: str | None,
    at: datetime,
    data: Mapping[str, JsonValue] | None = None,
) -> None:
    """A kernel journal event in CloudEvents 1.0 shape, in the change's transaction.

    `type` is `cardea.artifact.<kind>` (`claimed`, `released`, `claim_expired`); the data
    carry the claim's holder and epoch and, for a release, why.
    """
    namespace = str(row["namespace"])
    with borrow(conn) as tx:
        tx.append_event(
            namespace=namespace,
            event_type=f"cardea.artifact.{kind}",
            producer_id=producer,
            correlation_id=str(row["claim_id"]),
            task_id=task_id,
            at=at,
            payload={
                "specversion": "1.0",
                "id": f"{row['claim_id']}.{row['epoch']}.{kind}",
                "source": f"cardea://{namespace}",
                "type": f"cardea.artifact.{kind}",
                "subject": subject(row),
                "time": at.isoformat(),
                "data": {
                    "claim_id": row["claim_id"],
                    "repository": row["repository"],
                    "kind": row["kind"],
                    "key": row["key"],
                    "holder": row["holder"],
                    "epoch": row["epoch"],
                    "expires_at": row["lease_expires_at"],
                    "actor": producer,
                    **(data or {}),
                },
            },
        )


def give_back(
    conn: sa.Connection,
    row: sa.RowMapping,
    at: datetime,
    *,
    reason: str,
    actor: str,
    event: str,
    task_id: str | None = None,
    receipt_id: str | None = None,
    data: Mapping[str, JsonValue] | None = None,
) -> None:
    """End a live claim: `released_at` set, a journal event in the caller's transaction.

    The key's epoch is not touched: the next acquisition continues it, so the old holder's
    epoch is behind the new one and its calls are refused with `claim_lost`."""
    changed = conn.exec_driver_sql(
        "UPDATE artifact_claims SET released_at=?, release_reason=?, release_receipt_id=? "
        "WHERE claim_id=? AND released_at IS NULL",
        (stamp(at), reason, receipt_id, row["claim_id"]),
    ).rowcount
    assert changed == 1
    journal(
        conn,
        row,
        event,
        actor,
        task_id,
        at,
        {"reason": reason, "previous_holder": row["holder"], **(data or {})},
    )


def _claimed(row: sa.RowMapping) -> str:
    where = f"{row['kind']} {row['key']}" + (
        f" in {row['repository']}" if row["repository"] else ""
    )
    return (
        f"{where} is held by {row['holder']} at epoch {row['epoch']} until "
        f"{row['lease_expires_at']}"
    )


def _scope(namespace: str, repository: str) -> tuple[str, tuple[str, ...]]:
    """What bounds a key: a repository's claims are host-wide (ADR-044 decision 1), a name's
    are its namespace's."""
    if repository:
        return "repository=?", (repository,)
    return "repository='' AND namespace=?", (namespace,)


def _live(conn: sa.Connection, namespace: str, repository: str, kind: str) -> list[sa.RowMapping]:
    scope, values = _scope(namespace, repository)
    return list(
        conn.exec_driver_sql(
            f"SELECT * FROM artifact_claims WHERE {scope} AND kind=? AND released_at IS NULL "
            "ORDER BY rowid",
            (*values, kind),
        )
        .mappings()
        .all()
    )


# The gate: what a descriptor's `claims` field asks of the kernel at dispatch


def _argument(arguments: Mapping[str, JsonValue], pointer: str) -> JsonValue:
    try:
        value: JsonValue = jsonpointer.resolve_pointer(dict(arguments), pointer)
    except jsonpointer.JsonPointerException:
        return None
    return value


def _registry_requires(repository: str) -> bool:
    """Whether the host's repository registry requires claims for this repository. A broken
    registry fails the call, as it does for `env.try`."""
    registry = repositories.load()
    entry = registry.repositories.get(repository) if registry is not None else None
    return entry is not None and entry.claims == "required"


def gate(
    conn: sa.Connection,
    holder: str,
    spec: ClaimsGate,
    arguments: Mapping[str, JsonValue],
) -> dict[str, JsonValue] | None:
    """Check a call against the claims live now (ADR-044 decision 7), in every namespace.

    The call is refused (`artifact_claimed`) when its declared branch or change is held by
    another principal. With `paths`, the live path claims of its repository are returned for
    the context: `{"ours", "theirs", "required"}`, each entry `{key, holder, epoch,
    expires_at}`; the operation compares them with the paths of the change it carries.
    """
    repository = _argument(arguments, spec.repository)
    if not isinstance(repository, str) or not repository:
        raise Fault("invalid_arguments", "The claims argument must name a repository", 422)
    at = stamp(now())
    for kind, pointer in (("branch", spec.branch), ("change", spec.change)):
        value = _argument(arguments, pointer) if pointer else None
        if value is None:
            continue
        try:
            # What no claim could name is simply not held: the operation refuses it itself.
            key = artifact_keys.normalize(kind, value)
        except KeyRefused:
            continue
        other = (
            conn.exec_driver_sql(
                "SELECT * FROM artifact_claims WHERE repository=? AND kind=? "
                'AND "key"=? AND released_at IS NULL AND lease_expires_at>? AND holder!=?',
                (repository, kind, key, at, holder),
            )
            .mappings()
            .first()
        )
        if other is not None:
            raise Fault("artifact_claimed", _claimed(other), 409)
    if not spec.paths:
        return None
    rows = (
        conn.exec_driver_sql(
            "SELECT * FROM artifact_claims WHERE repository=? AND kind='path' "
            "AND released_at IS NULL AND lease_expires_at>? ORDER BY rowid LIMIT ?",
            (repository, at, MAX_GATE_CLAIMS + 1),
        )
        .mappings()
        .all()
    )
    if len(rows) > MAX_GATE_CLAIMS:
        raise Fault("claims_too_many", "This repository has too many live path claims", 409)
    ours: list[JsonValue] = []
    theirs: list[JsonValue] = []
    for row in rows:
        entry: dict[str, JsonValue] = {
            "key": row["key"],
            "holder": row["holder"],
            "epoch": row["epoch"],
            "expires_at": row["lease_expires_at"],
        }
        (ours if row["holder"] == holder else theirs).append(entry)
    return {"ours": ours, "theirs": theirs, "required": _registry_requires(repository)}


# Upkeep: the tick, an attempt start and a drained member


def renew_for_attempt(conn: sa.Connection, holder: str, attempt_deadline: datetime) -> int:
    """An attempt of the holder's run started: its live claims last at least until that
    attempt's deadline plus a margin. Nothing else renews a claim, except re-acquiring it."""
    until = attempt_deadline + timedelta(seconds=ATTEMPT_RENEWAL_MARGIN_SECONDS)
    return conn.exec_driver_sql(
        "UPDATE artifact_claims SET lease_expires_at=? WHERE holder=? AND released_at IS NULL "
        "AND lease_expires_at>? AND lease_expires_at<?",
        (stamp(until), holder, stamp(now()), stamp(until)),
    ).rowcount


def sweep(database: Database, runtime_id: str, at: datetime) -> int:
    """Release every claim whose lease has ended (`claim_expired`), up to a bounded batch."""
    with database.engine.begin() as conn:
        rows = (
            conn.exec_driver_sql(
                "SELECT * FROM artifact_claims WHERE released_at IS NULL AND lease_expires_at<=? "
                "ORDER BY lease_expires_at LIMIT ?",
                (stamp(at), SWEEP_LIMIT),
            )
            .mappings()
            .all()
        )
        for row in rows:
            give_back(
                conn, row, at, reason="lease_expired", actor=runtime_id, event="claim_expired"
            )
    return len(rows)


def release_for_member(conn: sa.Connection, principal: str, at: datetime, runtime_id: str) -> int:
    """A group member was removed: release its artifact claims (`member_removed`)."""
    rows = (
        conn.exec_driver_sql(
            "SELECT * FROM artifact_claims WHERE holder=? AND released_at IS NULL", (principal,)
        )
        .mappings()
        .all()
    )
    for row in rows:
        give_back(conn, row, at, reason="member_removed", actor=runtime_id, event="claim_expired")
    return len(rows)


class ArtifactClaims:
    """The built-in claim operations, bound to the service database."""

    def __init__(self, database: Database, max_per_holder: int = MAX_PER_HOLDER) -> None:
        self.database = database
        self.max_per_holder = max_per_holder
        self.handlers: dict[str, Handler] = {
            ACQUIRE: self.acquire,
            RELEASE: self.release,
            LIST: self.listing,
            FORCE_RELEASE: self.force_release,
        }

    def handler(self, name: str) -> Handler:
        return self.handlers[name]

    def reconciler(self, name: str) -> Reconciler | None:
        if name == ACQUIRE:
            return self._reconcile_taken
        return self._reconcile_given if name in WRITES else None

    # Shared checks, inside the call's own transaction

    @staticmethod
    def _authorize(
        conn: sa.Connection, context: OperationContext, action: str, repository: str = ""
    ) -> str:
        """The live ceiling on `claims:<action>` and, for a repository key, `repo:<alias>`.
        Returns the holder: the principal of the calling task, never an argument."""
        policy = Policy(conn)
        try:
            binding = policy.ceiling(context.task_id, f"claims:{action}")
            if repository:
                policy.ceiling(context.task_id, f"repo:{repository}")
        except Fault as denied:
            raise OperationRejected(denied.message, denied.code) from None
        return str(binding["agent_id"])

    @staticmethod
    def _fence(conn: sa.Connection, context: OperationContext) -> None:
        """Write only while this call's receipt is still running; recovery marks an
        interrupted call uncertain in its own transaction, so a write either lands while it
        runs (and the reconciler then finds it) or not at all."""
        state = conn.exec_driver_sql(
            "SELECT state FROM operations WHERE receipt_id=?", (context.receipt_id,)
        ).scalar()
        if state != "running":
            raise OperationRejected("This call is no longer running", "stale_call")

    @staticmethod
    def _row(conn: sa.Connection, namespace: str, claim_id: str) -> sa.RowMapping | None:
        return (
            conn.exec_driver_sql(
                "SELECT * FROM artifact_claims WHERE namespace=? AND claim_id=?",
                (namespace, claim_id),
            )
            .mappings()
            .first()
        )

    # Operations

    async def acquire(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> dict[str, JsonValue]:
        """Take a key, or renew the caller's own live claim of it.

        One `BEGIN IMMEDIATE` transaction sweeps the lapsed claims the key conflicts with,
        refuses a live conflicting claim of another principal (`artifact_claimed`, naming the
        holder, the key and when its lease ends), renews the caller's own claim of the same
        key keeping its epoch, and otherwise checks the holder's limit and inserts the claim
        at the key's next epoch. SQLite's single writer lets exactly one of several concurrent
        conflicting claims win.
        """
        kind = str(arguments["kind"])
        try:
            repository = artifact_keys.repository_alias(kind, arguments.get("repository"))
            key = artifact_keys.normalize(kind, arguments["key"])
        except KeyRefused as refused:
            raise OperationRejected(str(refused), "claim_key_invalid") from None
        lease = timedelta(seconds=_whole(arguments.get("lease_seconds", DEFAULT_LEASE_SECONDS)))
        note = str(arguments["note"]) if arguments.get("note") else None
        with self.database.engine.begin() as conn:
            holder = self._authorize(conn, context, "acquire", repository)
            namespace = context.namespace
            at = now()
            self._fence(conn, context)
            own: sa.RowMapping | None = None
            conflict: sa.RowMapping | None = None
            for row in _live(conn, namespace, repository, kind):
                if not artifact_keys.overlaps(kind, str(row["key"]), key):
                    continue
                if _lapsed(row, at):
                    # A lapsed claim the sweep has not reached yet is released first.
                    give_back(
                        conn,
                        row,
                        at,
                        reason="lease_expired",
                        actor=holder,
                        event="claim_expired",
                        task_id=context.task_id,
                    )
                elif row["holder"] != holder:
                    conflict = conflict or row
                elif row["key"] == key:
                    own = row
            if conflict is not None:
                raise OperationRejected(_claimed(conflict), "artifact_claimed")
            if own is not None:
                # An idempotent re-acquire is evidence the holder is alive: it renews.
                until = max(str(own["lease_expires_at"]), stamp(at + lease))
                conn.exec_driver_sql(
                    "UPDATE artifact_claims SET lease_expires_at=?, note=coalesce(?, note) "
                    "WHERE claim_id=?",
                    (until, note, own["claim_id"]),
                )
                renewed = self._row(conn, str(own["namespace"]), str(own["claim_id"]))
                assert renewed is not None
                return self._taken(renewed)
            check_may_claim(conn, holder)
            held = int(
                conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM artifact_claims WHERE holder=? AND released_at IS NULL "
                    "AND lease_expires_at>?",
                    (holder, stamp(at)),
                ).scalar_one()
            )
            if held >= self.max_per_holder:
                raise OperationRejected(
                    f"The holder already has {held} claim(s); the limit is {self.max_per_holder}",
                    "claim_limit",
                )
            epoch = _next_epoch(conn, namespace, repository, kind, key)
            claim_id = "ac-" + uuid4().hex
            conn.exec_driver_sql(
                'INSERT INTO artifact_claims(claim_id,namespace,repository,kind,"key",holder,'
                "epoch,lease_expires_at,created_at,note,receipt_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    claim_id,
                    namespace,
                    repository,
                    kind,
                    key,
                    holder,
                    epoch,
                    stamp(at + lease),
                    stamp(at),
                    note,
                    context.receipt_id,
                ),
            )
            taken = self._row(conn, namespace, claim_id)
            assert taken is not None
            journal(conn, taken, "claimed", holder, context.task_id, at)
            return self._taken(taken)

    @staticmethod
    def _taken(row: sa.RowMapping) -> dict[str, JsonValue]:
        epoch = int(row["epoch"])
        return {
            "claim_id": row["claim_id"],
            "epoch": epoch,
            "expires_at": row["lease_expires_at"],
            "idempotency_context": claim_context(str(row["claim_id"]), epoch),
        }

    async def release(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> dict[str, JsonValue]:
        """The holder gives a claim back; a stale holder is refused with `claim_lost`."""
        claim_id, epoch = str(arguments["claim_id"]), arguments["epoch"]
        with self.database.engine.begin() as conn:
            holder = self._authorize(conn, context, "acquire")
            row = self._row(conn, context.namespace, claim_id)
            if row is None:
                raise OperationRejected("No such claim", "claim_not_found")
            at = now()
            if (
                row["released_at"] is not None
                or row["holder"] != holder
                or row["epoch"] != epoch
                or _lapsed(row, at)
            ):
                current = _epoch(
                    conn, *(str(row[c]) for c in ("namespace", "repository", "kind", "key"))
                )
                raise OperationRejected(
                    f"This claim is no longer held at epoch {epoch}; its key is at epoch {current}",
                    "claim_lost",
                )
            self._fence(conn, context)
            give_back(
                conn,
                row,
                at,
                reason="released",
                actor=holder,
                event="released",
                task_id=context.task_id,
                receipt_id=context.receipt_id,
            )
        return self._given(row, at)

    async def force_release(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> dict[str, JsonValue]:
        """The namespace's supervisor takes a claim back from whoever holds it.

        Needs `claims:force_release` and the live authority of the task's supervisor: it must
        hold `groups.manage` in the namespace, as it does to apply a group or a collection.
        The holder is fenced: its epoch is behind the key's next acquisition, and its calls
        with it get `claim_lost`. A claim already given back is returned unchanged.
        """
        claim_id = str(arguments["claim_id"])
        with self.database.engine.begin() as conn:
            self._authorize(conn, context, "force_release")
            policy = Policy(conn)
            principal = str(policy.binding(context.task_id)["supervisor_id"])
            try:
                policy.require(principal, context.namespace, "groups.manage")
                policy.require("platform", context.namespace, "groups.manage")
            except Fault:
                raise OperationRejected(
                    "Only the namespace's supervisor may do this", "namespace_supervisor"
                ) from None
            row = self._row(conn, context.namespace, claim_id)
            if row is None:
                raise OperationRejected("No such claim", "claim_not_found")
            if row["released_at"] is not None:
                return self._given(row, datetime.fromisoformat(str(row["released_at"])))
            at = now()
            self._fence(conn, context)
            give_back(
                conn,
                row,
                at,
                reason="forced",
                actor=principal,
                event="released",
                task_id=context.task_id,
                receipt_id=context.receipt_id,
                data={"forced": True, "explanation": arguments["reason"]},
            )
        return self._given(row, at)

    @staticmethod
    def _given(row: sa.RowMapping, at: datetime) -> dict[str, JsonValue]:
        return {
            "claim_id": row["claim_id"],
            "epoch": row["epoch"],
            "released_at": stamp(at),
            "previous_holder": row["holder"],
        }

    async def listing(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> dict[str, JsonValue]:
        """The live claims that overlap a key, or all of them, oldest first.

        Needs `claims:read`. A repository's claims need `repo:<alias>` too and are those of
        every namespace, each with its holder and lease; so an unfiltered list shows the
        repositories the caller may use, and the names of its own namespace.
        """
        kind = arguments.get("kind")
        repository = arguments.get("repository")
        key = arguments.get("key")
        try:
            if key is not None:
                if kind is None:
                    raise KeyRefused("A key needs its kind")
                artifact_keys.repository_alias(str(kind), repository)
                key = artifact_keys.normalize(str(kind), key)
        except KeyRefused as refused:
            raise OperationRejected(str(refused), "claim_key_invalid") from None
        limit = _whole(arguments.get("limit", DEFAULT_PAGE))
        cursor = arguments.get("cursor")
        if cursor is not None and not (isinstance(cursor, str) and cursor.isdigit()):
            raise OperationRejected("cursor is not one this operation returned", "bad_cursor")
        at = stamp(now())
        with self.database.read() as conn:
            self._authorize(conn, context, "read", str(repository or ""))
            clauses = ["released_at IS NULL", "lease_expires_at>?", "rowid>?"]
            values: list[Any] = [at, int(cursor or 0)]
            if repository is not None:
                clauses.append("repository=?")
                values.append(repository)
            else:
                # Names are the caller's namespace's; a repository's claims are host-wide.
                allowed = self._visible(conn, context)
                aliases = ",".join("?" * len(allowed))
                clauses.append(f"((repository='' AND namespace=?) OR repository IN ({aliases}))")
                values.extend((context.namespace, *allowed))
            for column, value in (("kind", kind), ("holder", arguments.get("holder"))):
                if value is not None:
                    clauses.append(f"{column}=?")
                    values.append(value)
            rows = (
                conn.exec_driver_sql(
                    f"SELECT rowid AS seq, * FROM artifact_claims WHERE {' AND '.join(clauses)} "
                    "ORDER BY rowid LIMIT ?",
                    (*values, SCAN_LIMIT),
                )
                .mappings()
                .all()
            )
        claims: list[JsonValue] = []
        size = 0
        last = 0
        next_cursor: str | None = None
        for row in rows:
            if key is not None and not artifact_keys.overlaps(
                str(row["kind"]), str(row["key"]), str(key)
            ):
                continue
            shown = view(row)
            size += len(rfc8785.dumps(shown)) + 64
            if claims and (len(claims) >= limit or size > PAGE_BYTES):
                next_cursor = str(last)
                break
            claims.append(shown)
            last = int(row["seq"])
        else:
            if len(rows) == SCAN_LIMIT:
                next_cursor = str(rows[-1]["seq"])
        return {"claims": claims, "next_cursor": next_cursor}

    @staticmethod
    def _visible(conn: sa.Connection, context: OperationContext) -> list[str]:
        """The repository aliases with live claims whose `repo:<alias>` the caller holds."""
        policy = Policy(conn)
        found: list[str] = []
        for (alias,) in conn.exec_driver_sql(
            "SELECT DISTINCT repository FROM artifact_claims WHERE repository!='' "
            "AND released_at IS NULL ORDER BY repository",
        ):
            try:
                policy.ceiling(context.task_id, f"repo:{alias}")
            except Fault:
                continue
            found.append(str(alias))
        return found

    # Interrupted calls: an effect is applied exactly when the store shows its receipt

    async def _reconcile_taken(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> Reconciliation:
        return self._reconciled("receipt_id", context, self._taken)

    async def _reconcile_given(
        self, arguments: dict[str, JsonValue], context: OperationContext
    ) -> Reconciliation:
        return self._reconciled(
            "release_receipt_id", context, lambda row: self._given(row, _released(row))
        )

    def _reconciled(self, column: str, context: OperationContext, output: Any) -> Reconciliation:
        with self.database.read() as conn:
            row = (
                conn.exec_driver_sql(
                    f"SELECT * FROM artifact_claims WHERE namespace=? AND {column}=?",
                    (context.namespace, context.receipt_id),
                )
                .mappings()
                .first()
            )
        if row is None:
            # A renewal or a repeated force-release leaves no mark: it changes nothing a
            # second call would not, so it is reported as not applied and may be called again.
            return Reconciliation(applied=False)
        return Reconciliation(applied=True, output=output(row))


def _released(row: sa.RowMapping) -> datetime:
    return datetime.fromisoformat(str(row["released_at"]))


def _epoch(conn: sa.Connection, namespace: str, repository: str, kind: str, key: str) -> int:
    """The highest epoch the key has had, or 0."""
    scope, values = _scope(namespace, repository)
    return int(
        conn.exec_driver_sql(
            f"SELECT COALESCE(MAX(epoch), 0) FROM artifact_claims WHERE {scope} AND kind=? "
            'AND "key"=?',
            (*values, kind, key),
        ).scalar_one()
    )


def _next_epoch(conn: sa.Connection, namespace: str, repository: str, kind: str, key: str) -> int:
    return _epoch(conn, namespace, repository, kind, key) + 1


# Built-in descriptors

_REPOSITORY: dict[str, JsonValue] = {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,63}$"}
_KIND: dict[str, JsonValue] = {"enum": list(artifact_keys.KINDS)}
_CLAIM_ID: dict[str, JsonValue] = {"type": "string", "pattern": CLAIM_ID}
_EPOCH: dict[str, JsonValue] = {"type": "integer", "minimum": 1}
_HOLDER: dict[str, JsonValue] = {
    "type": "string",
    "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
}
_KEY: dict[str, JsonValue] = {
    "description": (
        "A path (relative to the repository root; a trailing / claims the subtree), a "
        "branch name, a pull-request number, or a free name"
    ),
    "type": ["string", "integer"],
    "minLength": 1,
    "maxLength": artifact_keys.MAX_PATH_BYTES,
    "minimum": 1,
}


def _descriptor(
    name: str,
    title: str,
    grant: str,
    effect: str,
    properties: dict[str, JsonValue],
    required: list[JsonValue],
    output: dict[str, JsonValue],
    **binding: JsonValue,
) -> OperationDescriptor:
    return OperationDescriptor.model_validate(
        {
            "tool": {
                "name": name,
                "title": title,
                "description": f"{title}. Needs the grant claims:{grant}.",
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
                "outputSchema": output,
            },
            "cardea": {
                "version": 1,
                "effect": effect,
                "handler": "cardea." + name,
                "timeout_seconds": 10,
                **binding,
            },
        },
        context={"builtin": True},
    )


_CLAIM: dict[str, JsonValue] = {"type": "object"}
DESCRIPTORS: tuple[OperationDescriptor, ...] = (
    _descriptor(
        ACQUIRE,
        "Claim a path, branch, pull request or name so no other agent builds it too, or renew "
        "your own claim of it. A repository key also needs repo:<alias>",
        "acquire",
        "effect",
        {
            "repository": _REPOSITORY,
            "kind": _KIND,
            "key": _KEY,
            "lease_seconds": {
                "type": "integer",
                "minimum": MIN_LEASE_SECONDS,
                "maximum": MAX_LEASE_SECONDS,
            },
            "note": {"type": "string", "maxLength": MAX_NOTE},
        },
        ["kind", "key"],
        {
            "type": "object",
            "properties": {
                "claim_id": _CLAIM_ID,
                "epoch": _EPOCH,
                "expires_at": {"type": "string"},
                "idempotency_context": {"type": "string"},
            },
            "required": ["claim_id", "epoch", "expires_at", "idempotency_context"],
        },
        reconciler="cardea.claims.reconcile",
    ),
    _descriptor(
        RELEASE,
        "Give back a claim you hold at its epoch",
        "acquire",
        "effect",
        {"claim_id": _CLAIM_ID, "epoch": _EPOCH},
        ["claim_id", "epoch"],
        {
            "type": "object",
            "properties": {
                "claim_id": _CLAIM_ID,
                "epoch": _EPOCH,
                "released_at": {"type": "string"},
                "previous_holder": {"type": "string"},
            },
            "required": ["claim_id", "epoch", "released_at"],
        },
        reconciler="cardea.claims.reconcile",
    ),
    _descriptor(
        LIST,
        "List the live claims that overlap a key, or all live claims, oldest first",
        "read",
        "read",
        {
            "repository": _REPOSITORY,
            "kind": _KIND,
            "key": _KEY,
            "holder": _HOLDER,
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
            "cursor": {"type": "string", "pattern": "^[0-9]{1,19}$"},
        },
        [],
        {
            "type": "object",
            "properties": {
                "claims": {"type": "array", "items": _CLAIM},
                "next_cursor": {"type": ["string", "null"]},
            },
            "required": ["claims", "next_cursor"],
        },
    ),
    _descriptor(
        FORCE_RELEASE,
        "Take a claim back from its holder, as the namespace's supervisor: the holder is fenced "
        "and its calls with that epoch are refused. A claim already given back is left as it is",
        "force_release",
        "effect",
        {"claim_id": _CLAIM_ID, "reason": {"type": "string", "minLength": 1, "maxLength": 500}},
        ["claim_id", "reason"],
        {
            "type": "object",
            "properties": {
                "claim_id": _CLAIM_ID,
                "epoch": _EPOCH,
                "released_at": {"type": "string"},
                "previous_holder": {"type": "string"},
            },
            "required": ["claim_id", "epoch", "released_at"],
        },
        reconciler="cardea.claims.reconcile",
    ),
)
