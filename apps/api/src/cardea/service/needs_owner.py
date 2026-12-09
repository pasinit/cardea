"""What waits on the owner, and the owner's decision (ADR-034 amendment 2026-12-06, ADR-046).

A collection's `turn.owner` block (`turn_spec.OwnerSpec`) says that its records can wait on
the group's supervisor and what the supervisor's decision does. This module names no
collection, role or title of its own; everything comes from that block.

`GET /v0.2/groups/{name}/needs-owner` lists, from the group's collections that have a
`turn.owner`, the records whose `waiting_on` is the block's `value` and whose state is not
terminal, longest wait first, each saying what is needed: the approval of a version
(`kind` is the approval's label, with `mock_version` and, when the item names one,
`mock_url`) or a question. Those two field names are the response contract's.
`POST /v0.2/groups/{name}/needs-owner/{record_id}/decision` records the owner's answer in the
block's `decisions_collection` in the same transaction, titled `<Label> approved: <record_id>
v<N>`, `<Label> changes requested: <record_id> v<N>` or `Owner answer: <record_id>`, and
hands the item's turn to the block's `hand_to`.

The rights are the supervisor's, as for the overview; a write also refuses a disabled
supervisor. A decision on an item that no longer waits on the owner is refused
(`not_waiting_on_owner`), so a repeated submit records nothing twice.
"""

import json
import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field

from cardea.service import records
from cardea.service.database import Fault
from cardea.service.models import now
from cardea.service.policy import Policy
from cardea.service.turn_spec import TURN_FIELDS, Approval, OwnerSpec, TurnSpec

if TYPE_CHECKING:
    from cardea.service.auth import Proof
    from cardea.service.kernel import Kernel

log = logging.getLogger(__name__)

MAX_ITEMS = 50
MAX_TITLE = 200
MAX_COMMENT = 4000
MAX_URL = 500
URL = re.compile(r"^(https://|/)[^\s<>\"']+$")
QUESTION = "question"


class DeadMailAction(BaseModel):
    """`POST /v0.2/groups/{name}/needs-owner/dead-mail/{delivery_id}`: retry or discard."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["retry", "discard"]


class OwnerDecision(BaseModel):
    """`POST /v0.2/groups/{name}/needs-owner/{record_id}/decision`: what the owner decides."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "request_changes", "answer"]
    comment: str = Field(default="", max_length=MAX_COMMENT)


@dataclass(frozen=True)
class Queue:
    """A collection whose records can wait on the owner, as its `turn` block says."""

    namespace: str
    collection: str
    turn: TurnSpec
    owner: OwnerSpec
    terminal: tuple[str, ...]


_reported: set[tuple[str, str]] = set()


def _parse(spec_json: str) -> tuple[TurnSpec | None, tuple[str, ...]]:
    """A stored collection spec's `turn` block and its terminal states. Raises ValueError
    when the spec or the block is malformed. Reading the block from the stored JSON, not from
    `records.CollectionSpec`, is the one place to change once that model carries it."""
    spec = json.loads(spec_json)
    if not isinstance(spec, dict):
        raise ValueError("a collection spec is an object")
    block = spec.get("turn")
    terminal = spec.get("terminal", [])
    if not isinstance(terminal, list) or not all(isinstance(s, str) for s in terminal):
        raise ValueError("terminal is a list of states")
    return (TurnSpec.model_validate(block) if block is not None else None), tuple(terminal)


def _report(namespace: str, collection: str) -> None:
    """Say once per process that a collection's turn block does not parse."""
    if (namespace, collection) in _reported:
        log.debug("collection %s/%s: turn block still does not parse", namespace, collection)
        return
    _reported.add((namespace, collection))
    log.warning("collection %s/%s has a turn block that does not parse", namespace, collection)


def turn_of(conn: sa.Connection, namespace: str, collection: str) -> TurnSpec | None:
    """The collection's turn block, or None: no such collection, it has none, or it does not
    parse."""
    row = records._row(conn, namespace, collection)
    if row is None:
        return None
    try:
        return _parse(row["spec_json"])[0]
    except ValueError:
        _report(namespace, collection)
        return None


def queues(
    conn: sa.Connection, namespace: str | None = None, names: Collection[str] | None = None
) -> list[Queue]:
    """The collections whose turn block names an owner, in namespace and name order.

    `namespace` and `names` narrow the search. A spec or block that does not parse is
    reported once and skipped, so one collection's bad configuration never hides the others'
    queues."""
    rows = conn.exec_driver_sql(
        "SELECT namespace,name,spec_json FROM collections WHERE deleted_at IS NULL "
        "AND CASE WHEN json_valid(spec_json) THEN json_extract(spec_json,'$.turn.owner') END "
        "IS NOT NULL AND (? IS NULL OR namespace=?) ORDER BY namespace,name",
        (namespace, namespace),
    ).all()
    found: list[Queue] = []
    for ns, name, spec_json in rows:
        if names is not None and name not in names:
            continue
        try:
            turn, terminal = _parse(spec_json)
        except ValueError:
            _report(ns, name)
            continue
        if turn is not None and turn.owner is not None:
            found.append(Queue(ns, name, turn, turn.owner, terminal))
    return found


def _version(approval: Approval | None, data: dict[str, Any]) -> int | None:
    """The version an item asks the owner to approve: the positive integer in the
    approval's `version_field`, else the number its `title_pattern` finds in the title."""
    if approval is None:
        return None
    found = data.get(approval.version_field)
    if isinstance(found, int) and not isinstance(found, bool) and found > 0:
        return found
    title = data.get("title")
    if approval.title_pattern is None or not isinstance(title, str):
        return None
    match = re.search(approval.title_pattern, title, re.IGNORECASE)
    try:
        return int(match.group(1)) if match else None
    except (TypeError, ValueError):  # the pattern's group held no number
        return None


def _view(row: sa.RowMapping, queue: Queue) -> dict[str, Any]:
    data = json.loads(row["data_json"])
    title = str(data.get("title") or row["record_id"])[:MAX_TITLE]
    approval = queue.owner.approval
    version = _version(approval, data)
    url = data.get(approval.url_field) if approval and approval.url_field else None
    since = data.get("waiting_since")
    kind = approval.label if approval is not None and version is not None else QUESTION
    # A version of 0 (a title saying `v0`) is an approval whose text asks a question, as before.
    if approval is not None and version:
        needed = f"Approve {approval.label} v{version}: {title}"
    else:
        needed = f"Answer a question: {title}"
    return {
        "record_id": row["record_id"],
        "kind": kind,
        "needed": needed,
        "title": title,
        "mock_version": version,
        "mock_url": url if version and isinstance(url, str) and URL.match(url) else None,
        "waiting_since": since if isinstance(since, str) else None,
        "state": row["state"],
    }


def _items(conn: sa.Connection, found: list[Queue]) -> list[tuple[Queue, sa.RowMapping]]:
    """The records that wait on their collection's owner value and are not finished, longest
    wait first across the collections (one namespace's), at most `MAX_ITEMS + 1`."""
    if not found:
        return []
    by_name = {queue.collection: queue for queue in found}
    clauses: list[str] = []
    args: list[Any] = [found[0].namespace]
    for queue in found:
        skip = (
            f" AND state NOT IN ({','.join('?' * len(queue.terminal))})" if queue.terminal else ""
        )
        clauses.append(f"(collection=? AND json_extract(data_json,'$.waiting_on')=?{skip})")
        args += [queue.collection, queue.owner.value, *queue.terminal]
    rows = conn.exec_driver_sql(
        "SELECT collection,record_id,state,data_json FROM records WHERE namespace=? "
        f"AND ({' OR '.join(clauses)}) "
        "ORDER BY json_extract(data_json,'$.waiting_since') IS NULL,"
        "json_extract(data_json,'$.waiting_since'),seq LIMIT ?",
        (*args, MAX_ITEMS + 1),
    ).mappings()
    return [(by_name[row["collection"]], row) for row in rows]


def _preview(parts_json: str) -> str:
    try:
        parts = json.loads(parts_json)
    except ValueError:
        return ""
    for part in parts if isinstance(parts, list) else []:
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str) and text.strip():
            return text.strip()[:MAX_TITLE]
    return ""


def _mail(conn: sa.Connection, namespace: str, owner: str) -> tuple[list[dict[str, Any]], ...]:
    """The owner's mail: unanswered questions (they wait on the owner) and the updates feed.

    A question is answered once the owner sent its sender a later message. Messages the
    owner sent, and kernel notices, are neither.
    """
    base = (
        "SELECT m.message_id,m.sender_id,m.owner_kind,m.parts_json,m.created_at "
        "FROM mailbox_messages m WHERE m.namespace=? AND m.kind='message' AND "
        "m.to_kind='instance' AND m.to_address=? AND m.sender_id<>? AND "
    )
    unanswered = (
        "m.owner_kind='question' AND NOT EXISTS(SELECT 1 FROM mailbox_messages a "
        "WHERE a.namespace=m.namespace AND a.sender_id=? AND a.to_kind='instance' AND "
        "a.to_address=m.sender_id AND a.created_at>m.created_at) "
    )
    others = "m.owner_kind<>'question' "
    order = "ORDER BY m.created_at DESC,m.message_id LIMIT ?"

    def fetch(sql: str, args: tuple[Any, ...]) -> list[sa.RowMapping]:
        # Separate queries, each with its own limit, so a burst of updates or of answered
        # questions never pushes an unanswered question out of the window.
        return list(conn.exec_driver_sql(base + sql + order, args).mappings())

    def entry(row: sa.RowMapping) -> dict[str, Any]:
        return {
            "message_id": row["message_id"],
            "sender": row["sender_id"],
            "title": _preview(row["parts_json"]) or "(no text)",
            "created_at": row["created_at"],
        }

    found = fetch(unanswered, (namespace, owner, owner, owner, MAX_ITEMS))
    rest = fetch(others, (namespace, owner, owner, MAX_ITEMS))
    return [entry(r) for r in found], [entry(r) for r in rest]


DEAD_MAIL = (
    "SELECT d.delivery_id,d.message_id,COALESCE(d.recipient_id,d.pool) AS recipient,"
    "d.deliveries,d.updated_at,m.parts_json FROM mailbox_deliveries d "
    "JOIN mailbox_messages m USING(message_id) WHERE d.namespace=? AND d.state='dead' "
    "AND m.kind='message' AND m.supervisor_id=? AND NOT EXISTS(SELECT 1 FROM "
    "mailbox_dead_actions a WHERE a.delivery_id=d.delivery_id) "
    "ORDER BY d.updated_at,d.delivery_id LIMIT ?"
)


def _dead_mail(conn: sa.Connection, namespace: str, owner: str) -> list[dict[str, Any]]:
    """Undeliverable mail the owner may retry or discard, oldest first."""
    rows = conn.exec_driver_sql(DEAD_MAIL, (namespace, owner, MAX_ITEMS)).mappings()
    return [
        {
            "delivery_id": r["delivery_id"],
            "message_id": r["message_id"],
            "recipient": r["recipient"],
            "attempts": r["deliveries"],
            "title": _preview(r["parts_json"]) or "(no text)",
            "failed_at": r["updated_at"],
        }
        for r in rows
    ]


def view(kernel: "Kernel", proof: "Proof", namespace: str, name: str) -> dict[str, Any]:
    from cardea.service.team_status import _check, _envelope

    with kernel.database.read() as conn:
        supervisor, group = _check(conn, proof, namespace, name)
        rows = _items(conn, queues(conn, namespace, group.collections))
        questions, updates = _mail(conn, namespace, supervisor)
        dead = _dead_mail(conn, namespace, supervisor)
        shown = rows[:MAX_ITEMS]
        return {
            **_envelope(name, namespace, now()),
            "items": [_view(row, queue) for queue, row in shown],
            "questions": questions,
            "updates": updates,
            "waiting_count": len(shown) + len(questions),
            "dead_mail": dead,
            "truncated": max(0, len(rows) - MAX_ITEMS),
        }


def _title(approval: Approval | None, record_id: str, version: int | None, decision: str) -> str:
    """The decision record's title: `<Label> approved: <record_id> v<N>` and `<Label> changes
    requested: <record_id> v<N>` for an approval, `Owner answer: <record_id>` otherwise."""
    if approval is None or version is None:
        return f"Owner answer: {record_id}"
    label = approval.label[:1].upper() + approval.label[1:]
    if decision == "approve":
        return f"{label} approved: {record_id} v{version}"
    return f"{label} changes requested: {record_id} v{version}"


def _hand_to(data: dict[str, Any], value: str, at: datetime) -> dict[str, Any]:
    """`data` with the turn on `value`; `waiting_since` resets only when the value changes."""
    new = {k: v for k, v in data.items() if k not in TURN_FIELDS}
    same = data.get("waiting_on") == value and isinstance(data.get("waiting_since"), str)
    new["waiting_on"] = value
    new["waiting_since"] = data["waiting_since"] if same else at.isoformat()
    return new


def decide(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    record_id: str,
    body: OwnerDecision,
) -> dict[str, Any]:
    from cardea.service.groups import _owned

    comment = body.comment.strip()
    with kernel.database.engine.begin() as conn:
        principal = proof.resolve(conn)
        _owned(conn, principal, namespace, name)
        policy = Policy(conn)
        policy.principal(principal)
        policy.require(principal, namespace, "groups.manage")
        spec_json = conn.exec_driver_sql(
            "SELECT spec_json FROM agent_groups WHERE namespace=? AND name=?", (namespace, name)
        ).scalar_one()
        grouped = json.loads(spec_json).get("collections", [])
        owned = queues(conn, namespace, grouped)

        def recordable(queue: Queue) -> bool:
            return queue.owner.decisions_collection in grouped

        # As before, a group that cannot record decisions is refused before any lookup.
        if owned and not any(recordable(queue) for queue in owned):
            raise Fault("collection_not_found", "No accessible collection", 404)
        found = None
        for queue in owned:
            row = (
                conn.exec_driver_sql(
                    "SELECT * FROM records WHERE namespace=? AND collection=? AND record_id=?",
                    (namespace, queue.collection, record_id),
                )
                .mappings()
                .first()
            )
            if row is not None:
                found = (queue, row)
                break
        if found is None:
            raise Fault("record_not_found", "No such record", 404)
        queue, row = found
        owner = queue.owner
        if owner.decisions_collection is None or not recordable(queue):
            raise Fault("collection_not_found", "No accessible collection", 404)
        data = json.loads(row["data_json"])
        if data.get("waiting_on") != owner.value or row["state"] in queue.terminal:
            raise Fault("not_waiting_on_owner", "The item does not wait on the owner", 409)
        version = _version(owner.approval, data)
        if (version is not None) == (body.decision == "answer"):
            raise Fault("decision_invalid", "That decision does not fit this item", 400)
        if body.decision != "approve" and not comment:
            raise Fault("comment_required", "A comment is needed with this decision", 400)
        at = now()
        title = _title(owner.approval, record_id, version, body.decision)
        text = comment or "Approved by the owner."
        collection = records._row(conn, namespace, owner.decisions_collection)
        if collection is None:
            raise Fault("collection_not_found", "No accessible collection", 404)
        cspec = records.load_spec(collection["spec_json"])
        stamp = at.isoformat()
        created: dict[str, Any] = {
            "collection": owner.decisions_collection,
            "record_id": "rec-" + uuid4().hex,
            "data": {"title": title, "decision": f"{text}\n(Owner, from the dashboard.)"},
            "labels": [],
            "links": [],
            "state": cspec.initial,
            "holder": None,
            "claim_epoch": 0,
            "lease_expires_at": None,
            "version": 1,
            "created_by": principal,
            "created_at": stamp,
            "updated_at": stamp,
        }
        conn.exec_driver_sql(
            "INSERT INTO records(namespace,collection,record_id,data_json,labels_json,"
            "links_json,state,version,created_by,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,1,?,?,?)",
            (
                namespace,
                owner.decisions_collection,
                created["record_id"],
                json.dumps(created["data"]),
                "[]",
                "[]",
                created["state"],
                principal,
                stamp,
                stamp,
            ),
        )
        records.append_history(conn, namespace, "created", principal, None, None, None, created)
        records.journal(conn, namespace, "created", created, principal, None, at, {})
        old = records.record_view(row)
        new_data = _hand_to(data, owner.hand_to, at)
        new_data["owner_decision"] = {"decision": body.decision, "at": stamp}
        conn.exec_driver_sql(
            "UPDATE records SET data_json=?,version=version+1,updated_at=? WHERE seq=?",
            (json.dumps(new_data), stamp, row["seq"]),
        )
        updated = {**old, "data": new_data, "version": int(row["version"]) + 1, "updated_at": stamp}
        detail = {"decision": body.decision, "decision_record": created["record_id"]}
        records.append_history(
            conn, namespace, "updated", principal, None, None, old, updated, detail
        )
        records.journal(conn, namespace, "updated", updated, principal, None, at, {})
    return {
        "schema_version": "0.2",
        "record_id": record_id,
        "decision": body.decision,
        "recorded_as": title,
        "decision_record_id": created["record_id"],
        "recorded_at": stamp,
    }


def act_on_dead_mail(
    kernel: "Kernel",
    proof: "Proof",
    namespace: str,
    name: str,
    delivery_id: int,
    body: DeadMailAction,
) -> dict[str, Any]:
    """Retry (queue a fresh delivery of the message) or discard one undeliverable delivery.

    Each choice is one receipt row, written in the same transaction as its effect; a
    delivery already settled by a choice is refused (`dead_mail_settled`), so a repeated
    submit does nothing twice. A discarded delivery no longer counts as undeliverable.
    """
    from cardea.service import mailbox
    from cardea.service.groups import _owned

    with kernel.database.engine.begin() as conn:
        principal = proof.resolve(conn)
        _owned(conn, principal, namespace, name)
        policy = Policy(conn)
        policy.principal(principal)
        policy.require(principal, namespace, "groups.manage")
        row = (
            conn.exec_driver_sql(
                "SELECT d.*,m.supervisor_id FROM mailbox_deliveries d JOIN mailbox_messages m "
                "USING(message_id) WHERE d.namespace=? AND d.delivery_id=? AND d.state='dead' "
                "AND m.supervisor_id=?",
                (namespace, delivery_id, principal),
            )
            .mappings()
            .first()
        )
        if row is None:
            raise Fault("dead_mail_not_found", "No such undeliverable mail", 404)
        if conn.exec_driver_sql(
            "SELECT 1 FROM mailbox_dead_actions WHERE delivery_id=?", (delivery_id,)
        ).first():
            raise Fault("dead_mail_settled", "That mail was already retried or discarded", 409)
        at = now()
        retry_id: int | None = None
        if body.action == "retry":
            # A pool delivery is unbound again, so any active member can take it.
            retry_id = int(
                conn.exec_driver_sql(
                    "INSERT INTO mailbox_deliveries(message_id,namespace,recipient_id,pool,"
                    "state,deliveries,updated_at) VALUES (?,?,?,?,'pending',0,?) "
                    "RETURNING delivery_id",
                    (
                        row["message_id"],
                        namespace,
                        None if row["pool"] else row["recipient_id"],
                        row["pool"],
                        at.isoformat(),
                    ),
                ).scalar_one()
            )
            mailbox._history(conn, retry_id, "created", at)
        receipt = "receipt-" + uuid4().hex
        try:
            # The unique key on delivery_id settles a race between two choices: the
            # loser raises here and its fresh delivery rolls back with the transaction.
            conn.exec_driver_sql(
                "INSERT INTO mailbox_dead_actions(receipt_id,delivery_id,action,actor,"
                "retry_delivery_id,at) VALUES (?,?,?,?,?,?)",
                (receipt, delivery_id, body.action, principal, retry_id, at.isoformat()),
            )
        except sa.exc.IntegrityError as exc:
            raise Fault(
                "dead_mail_settled", "That mail was already retried or discarded", 409
            ) from exc
    return {
        "schema_version": "0.2",
        "delivery_id": delivery_id,
        "action": body.action,
        "retry_delivery_id": retry_id,
        "receipt_id": receipt,
        "recorded_at": at.isoformat(),
    }
