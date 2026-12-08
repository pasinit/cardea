"""Claims on artifacts (ADR-044): atomic exclusive claims on paths, branches, changes and
names, fencing, renewal, expiry, drain and the supervisor's force release; portable fakes
only. The repository gates are in test_artifact_claims_vcs.py."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
from test_records import PRINCIPALS, SUPERVISOR, Auth, FakeClient, document

from cardea.kernel.store import StoreError
from cardea.service import artifact_claims, claims, operation_runtime
from cardea.service import kernel as handlers
from cardea.service.auth import Authentication
from cardea.service.database import Database, Fault, borrow
from cardea.service.kernel import Kernel, provision
from cardea.service.models import RIGHTS, OperationTaskRequest, Permission, Provisioning, now
from cardea.service.operation_runtime import OperationRuntime
from cardea.service.operations import OperationContext, OperationRejected, Registry
from cardea.service.records import stamp

MEMBER = ("claims:read", "claims:acquire", "repo:cardea")
SEQUENCE = count()
Result = tuple[str, dict[str, Any] | None, str | None, str]


def provisioning() -> Provisioning:
    """The supervisor holds every claims right and both repositories; `outsider` can
    force-release but holds no `groups.manage`, so it is not the namespace's supervisor."""
    rights = (
        *SUPERVISOR,
        "claims:read",
        "claims:acquire",
        "claims:force_release",
        "repo:cardea",
        "repo:other",
    )
    base = document(rights)
    outsider = tuple(
        Permission(
            principal_id="outsider",
            namespace="test",
            operation=right,
            delegate=True,
            expires_at=now() + timedelta(hours=1),
        )
        for right in (
            *RIGHTS,
            "claims:read",
            "claims:acquire",
            "claims:force_release",
            "repo:cardea",
        )
    )

    def there(rules: tuple[Permission, ...]) -> tuple[Permission, ...]:
        """The same rights in a second namespace, which shares the host's repositories."""
        return tuple(p.model_copy(update={"namespace": "other"}) for p in rules)

    return Provisioning(
        principals=PRINCIPALS,
        permissions=(*base.permissions, *there(base.permissions), *outsider),
        platform=(*base.platform, *there(base.platform)),
    )


def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Kernel:
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(operation_runtime, "LEASE_MARGIN", 0.3)
    db = Database(tmp_path / "data")
    db.migrate()
    registry = Registry((), {})
    provision(db, provisioning(), registry)
    return Kernel(db, cast(Authentication, Auth()), operations=registry)


@pytest.fixture
def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kernel]:
    instance = build(tmp_path, monkeypatch)
    try:
        yield instance
    finally:
        instance.database.close()


def call(
    kernel: Kernel,
    operation: str,
    arguments: dict[str, Any],
    *,
    agent: str = "a1",
    grants: tuple[str, ...] = MEMBER,
    who: str = "supervisor",
    between: Callable[[], None] | None = None,
    namespace: str = "test",
) -> Result:
    """One operation task: (task state, output, failure code, failure summary). `between`
    runs after the task is admitted and before it executes."""
    request = OperationTaskRequest.model_validate(
        {
            "request_id": f"c-{next(SEQUENCE)}",
            "agent_id": agent,
            "namespace": namespace,
            "objective": f"call {operation}",
            "operation": operation,
            "arguments": arguments,
            "grants": ["objects.read", "objects.write", *grants],
        }
    )
    task_id = kernel.submit(kernel.auth.validate(who), request).task.task_id
    if between is not None:
        between()
    state = OperationRuntime(kernel).execute(task_id)
    try:
        with kernel.database.engine.begin() as conn, borrow(conn) as tx:
            receipt = tx.get_operation(task_id, "execute")
    except StoreError:
        # Refused at admission (the arguments break the schema): no receipt, no call.
        return state, None, "not_admitted", ""
    output = receipt.result.get("output") if receipt.result else None
    code = receipt.failure.code if receipt.failure else None
    summary = str(receipt.failure.details.get("summary", "")) if receipt.failure else ""
    return state, cast("dict[str, Any] | None", output), code, summary


def refused_by_schema(kernel: Kernel, operation: str, arguments: dict[str, Any]) -> None:
    """A call whose arguments break the operation's schema is refused when it is submitted."""
    with pytest.raises(Fault) as refused:
        call(kernel, operation, arguments)
    assert refused.value.code == "invalid_arguments"


def acquire(
    kernel: Kernel,
    key: Any,
    kind: str = "path",
    agent: str = "a1",
    repository: str | None = "cardea",
    **more: Any,
) -> Result:
    arguments = {"kind": kind, "key": key, **more}
    if repository is not None and kind != "name":
        arguments["repository"] = repository
    return call(kernel, "claims.acquire", arguments, agent=agent)


def taken(kernel: Kernel, key: Any, kind: str = "path", agent: str = "a1", **more: Any) -> Any:
    state, output, code, _ = acquire(kernel, key, kind, agent, **more)
    assert state == "succeeded" and output is not None, code
    return output


def release(kernel: Kernel, claim: dict[str, Any], agent: str = "a1", epoch: int = 0) -> Result:
    return call(
        kernel,
        "claims.release",
        {"claim_id": claim["claim_id"], "epoch": epoch or claim["epoch"]},
        agent=agent,
    )


def force(
    kernel: Kernel, claim: dict[str, Any], *, agent: str = "a2", who: str = "supervisor"
) -> Result:
    return call(
        kernel,
        "claims.force_release",
        {"claim_id": claim["claim_id"], "reason": "holder unresponsive"},
        agent=agent,
        grants=(*MEMBER, "claims:force_release"),
        who=who,
    )


def elsewhere(
    kernel: Kernel, operation: str, arguments: dict[str, Any], agent: str = "a2"
) -> Result:
    """The same call from the second namespace, which shares the host's repositories."""
    return call(kernel, operation, arguments, agent=agent, namespace="other")


def listed(kernel: Kernel, agent: str = "a1", grants: tuple[str, ...] = MEMBER, **args: Any) -> Any:
    state, output, code, _ = call(kernel, "claims.list", args, agent=agent, grants=grants)
    assert state == "succeeded" and output is not None, code
    return output


def rows(kernel: Kernel, where: str = "1=1", *values: Any) -> list[dict[str, Any]]:
    with kernel.database.read() as conn:
        return [
            dict(r)
            for r in conn.exec_driver_sql(
                f"SELECT * FROM artifact_claims WHERE {where} ORDER BY rowid", values
            )
            .mappings()
            .all()
        ]


def journal(kernel: Kernel, event_type: str) -> list[dict[str, Any]]:
    with kernel.database.read() as conn:
        return [
            json.loads(r[0])
            for r in conn.exec_driver_sql(
                "SELECT payload FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            )
        ]


def lapse(kernel: Kernel, claim_id: str, seconds: int = 1) -> None:
    """Make a claim's lease end `seconds` ago, as time passing would."""
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE artifact_claims SET lease_expires_at=? WHERE claim_id=?",
            (stamp(now() - timedelta(seconds=seconds)), claim_id),
        )


# Atomic, exclusive claims (acceptance tests 1 and 2)


def test_concurrent_conflicting_claims_have_exactly_one_winner(kernel: Kernel) -> None:
    tasks = []
    for n in range(20):
        # The subtree and a file inside it, from two principals, ten calls each.
        key = "apps/web/static/" if n % 2 else "apps/web/static/app.css"
        request = OperationTaskRequest.model_validate(
            {
                "request_id": f"race-{n}",
                "agent_id": "a1" if n % 2 else "a2",
                "namespace": "test",
                "objective": "claim",
                "operation": "claims.acquire",
                "arguments": {"repository": "cardea", "kind": "path", "key": key},
                "grants": ["objects.read", "objects.write", *MEMBER],
            }
        )
        tasks.append(kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id)
    with ThreadPoolExecutor(max_workers=8) as pool:
        states = list(pool.map(OperationRuntime(kernel).execute, tasks))
    (winner,) = rows(kernel)
    # The winner's other nine calls are idempotent renewals; every call of the other lost.
    assert states.count("succeeded") == 10 and states.count("failed") == 10
    assert winner["epoch"] == 1 and winner["released_at"] is None
    assert len(journal(kernel, "cardea.artifact.claimed")) == 1
    loser = "a2" if winner["holder"] == "a1" else "a1"
    other = "apps/web/static/app.css" if loser == "a2" else "apps/web/static/"
    state, _, code, summary = acquire(kernel, other, agent=loser)
    assert (state, code) == ("failed", "artifact_claimed")
    assert winner["holder"] in summary and winner["key"] in summary
    assert winner["lease_expires_at"] in summary


def test_paths_conflict_by_segment_not_by_character(kernel: Kernel) -> None:
    taken(kernel, "apps/web")
    taken(kernel, "apps/webhooks/", agent="a2")
    assert acquire(kernel, "apps/web/", agent="a2")[2] == "artifact_claimed"
    taken(kernel, "apps/api/", agent="a2")
    assert acquire(kernel, "apps/api/x.py")[2] == "artifact_claimed"
    # A name is only itself; so is a branch.
    taken(kernel, "api:/v1", "name")
    assert acquire(kernel, "api:/v1", "name", agent="a2")[2] == "artifact_claimed"
    taken(kernel, "api:/v1/tasks", "name", agent="a2")


def test_a_principal_does_not_conflict_with_itself(kernel: Kernel) -> None:
    subtree = taken(kernel, "apps/web/")
    inside = taken(kernel, "apps/web/static/app.css")
    assert inside["claim_id"] != subtree["claim_id"]
    assert acquire(kernel, "apps/web/other.css", agent="a2")[2] == "artifact_claimed"


def test_the_same_key_in_another_repository_or_kind_is_another_claim(kernel: Kernel) -> None:
    taken(kernel, "app.css")
    state, _, code, _ = call(
        kernel,
        "claims.acquire",
        {"repository": "other", "kind": "path", "key": "app.css"},
        agent="a2",
        grants=(*MEMBER, "repo:other"),
    )
    assert (state, code) == ("succeeded", None)
    taken(kernel, "app.css", "name", agent="a2")


def test_branches_and_changes_are_claimed_by_exact_key(kernel: Kernel) -> None:
    taken(kernel, "agent/eng/rec-1", "branch")
    assert acquire(kernel, "agent/eng/rec-1", "branch", agent="a2")[2] == "artifact_claimed"
    taken(kernel, "agent/eng/rec-1/sub", "branch", agent="a2")
    # A change is a number, in either spelling.
    taken(kernel, 12, "change")
    assert acquire(kernel, "12", "change", agent="a2")[2] == "artifact_claimed"
    taken(kernel, 120, "change", agent="a2")


def test_keys_that_cannot_be_claimed_are_refused_with_the_reason(kernel: Kernel) -> None:
    for kind, key in (
        ("path", "../etc"),
        ("path", "/abs"),
        ("path", "a//b"),
        ("path", "cafe\u0301.css"),
        ("path", "\u00e9" * 257),
        ("branch", "a..b"),
        ("change", "0"),
        ("name", "-x"),
    ):
        state, _, code, summary = acquire(kernel, key, kind)
        assert (state, code) == ("failed", "claim_key_invalid"), (kind, key, summary)
        assert summary
    # A name has no repository; a repository kind needs one.
    assert acquire(kernel, "x", "name", repository=None)[0] == "succeeded"
    state, _, code, _ = call(
        kernel, "claims.acquire", {"repository": "cardea", "kind": "name", "key": "y"}
    )
    assert code == "claim_key_invalid"
    state, _, code, _ = call(kernel, "claims.acquire", {"kind": "path", "key": "a"})
    assert code == "claim_key_invalid"
    assert [r["key"] for r in rows(kernel)] == ["x"]


# Authority (acceptance test 7)


def test_claiming_needs_the_grant_and_a_repository_key_needs_the_repo_grant(
    kernel: Kernel,
) -> None:
    arguments = {"repository": "cardea", "kind": "path", "key": "a.css"}
    for operation, args in (
        ("claims.acquire", arguments),
        ("claims.release", {"claim_id": "ac-" + "0" * 32, "epoch": 1}),
    ):
        state, _, code, _ = call(kernel, operation, args, grants=("claims:read", "repo:cardea"))
        assert (state, code) == ("failed", "task_grant_denied")
    state, _, code, _ = call(kernel, "claims.list", {}, grants=("claims:acquire", "repo:cardea"))
    assert (state, code) == ("failed", "task_grant_denied")
    # Without repo:<alias> a repository key is refused; a name needs none.
    state, _, code, _ = call(kernel, "claims.acquire", arguments, grants=("claims:acquire",))
    assert (state, code) == ("failed", "task_grant_denied")
    state, _, code, _ = call(
        kernel,
        "claims.acquire",
        {"kind": "name", "key": "design-system"},
        grants=("claims:acquire",),
    )
    assert (state, code) == ("succeeded", None)
    assert [r["key"] for r in rows(kernel)] == ["design-system"]


def test_the_grant_is_checked_live_under_the_ceiling(kernel: Kernel) -> None:
    claim = taken(kernel, "a.css")

    def revoke() -> None:
        with kernel.database.engine.begin() as conn:
            conn.exec_driver_sql(
                "DELETE FROM policies WHERE principal_id='supervisor' "
                "AND operation='claims:acquire'"
            )

    # Admitted while the supervisor held the right; its loss stops the call before it acts.
    state, output, _, _ = call(
        kernel, "claims.release", {"claim_id": claim["claim_id"], "epoch": 1}, between=revoke
    )
    assert state == "failed" and output is None
    assert rows(kernel)[0]["released_at"] is None


def test_the_holder_is_the_calling_principal_not_a_named_one(kernel: Kernel) -> None:
    # No argument names a holder: the schema refuses an extra one.
    refused_by_schema(
        kernel,
        "claims.acquire",
        {"repository": "cardea", "kind": "path", "key": "a", "holder": "a2"},
    )
    assert rows(kernel) == []
    taken(kernel, "a.css", agent="a2")
    assert rows(kernel)[0]["holder"] == "a2"


# Holder limit and the lifecycle


def test_a_holder_is_limited_in_live_claims(kernel: Kernel) -> None:
    kernel.artifact_claims.max_per_holder = 2
    taken(kernel, "a/")
    first = taken(kernel, "b.css")
    assert acquire(kernel, "c.css")[2] == "claim_limit"
    # Renewing a claim it holds is not a new claim; another principal has its own count.
    assert taken(kernel, "b.css")["claim_id"] == first["claim_id"]
    taken(kernel, "c.css", agent="a2")
    release(kernel, first)
    taken(kernel, "c-mine.css")


def test_acquire_returns_the_claim_epoch_and_idempotency_context(kernel: Kernel) -> None:
    claim = taken(kernel, "a.css", note="restyle")
    assert claim["epoch"] == 1 and claim["claim_id"].startswith("ac-")
    assert claim["idempotency_context"] == f"{claim['claim_id']}.1"
    expires = datetime.fromisoformat(claim["expires_at"])
    assert timedelta(hours=3, minutes=59) < expires - now() <= timedelta(hours=4)
    (stored,) = rows(kernel)
    assert (stored["holder"], stored["note"]) == ("a1", "restyle") and stored["receipt_id"]


def test_re_acquiring_renews_and_keeps_the_epoch(kernel: Kernel) -> None:
    first = taken(kernel, "a.css", lease_seconds=600)
    again = taken(kernel, "a.css", lease_seconds=3600)
    assert again["claim_id"] == first["claim_id"] and again["epoch"] == 1
    assert again["expires_at"] > first["expires_at"]
    # A shorter lease never shortens a claim.
    assert taken(kernel, "a.css", lease_seconds=300)["expires_at"] == again["expires_at"]
    assert len(rows(kernel)) == 1 and len(journal(kernel, "cardea.artifact.claimed")) == 1


def test_lease_bounds_are_enforced_by_the_schema(kernel: Kernel) -> None:
    for seconds in (299, 7 * 24 * 3600 + 1):
        refused_by_schema(
            kernel,
            "claims.acquire",
            {"repository": "cardea", "kind": "path", "key": "a.css", "lease_seconds": seconds},
        )
    assert rows(kernel) == []
    taken(kernel, "a.css", lease_seconds=300)
    taken(kernel, "b.css", lease_seconds=7 * 24 * 3600)


def test_release_ends_the_claim_and_the_key_continues_its_epoch(kernel: Kernel) -> None:
    first = taken(kernel, "a.css")
    state, output, _, _ = release(kernel, first)
    assert state == "succeeded" and output is not None and output["claim_id"] == first["claim_id"]
    (stored,) = rows(kernel)
    assert stored["released_at"] and stored["release_reason"] == "released"
    # Another principal takes it at once; the epoch of the key continues.
    second = taken(kernel, "a.css", agent="a2")
    assert second["claim_id"] != first["claim_id"] and second["epoch"] == 2
    # The old holder's epoch is behind: it is fenced.
    assert release(kernel, first)[2] == "claim_lost"
    assert release(kernel, second, agent="a2")[0] == "succeeded"
    assert taken(kernel, "a.css")["epoch"] == 3
    assert [r["epoch"] for r in rows(kernel)] == [1, 2, 3]


def test_only_the_holder_at_the_current_epoch_releases(kernel: Kernel) -> None:
    claim = taken(kernel, "a.css")
    assert release(kernel, claim, agent="a2")[2] == "claim_lost"
    assert release(kernel, claim, epoch=2)[2] == "claim_lost"
    state, _, code, summary = release(kernel, {"claim_id": "ac-" + "0" * 32, "epoch": 1})
    assert (state, code) == ("failed", "claim_not_found") and summary
    assert rows(kernel)[0]["released_at"] is None
    assert release(kernel, claim)[0] == "succeeded"
    # Released twice: the second call no longer holds anything.
    assert release(kernel, claim)[2] == "claim_lost"


# Expiry by the tick, with fencing (acceptance test 3)


def test_an_expired_claim_is_released_by_the_tick_and_its_holder_is_fenced(
    kernel: Kernel,
) -> None:
    old = taken(kernel, "apps/web/", lease_seconds=300)
    lapse(kernel, old["claim_id"])
    assert acquire(kernel, "apps/web/x.css", agent="a2")[0] == "succeeded"  # swept on the way
    (stale, fresh) = rows(kernel)
    assert stale["released_at"] and stale["release_reason"] == "lease_expired"
    assert fresh["released_at"] is None and fresh["epoch"] == 1
    # The tick releases what nothing else reached, with a claim_expired event for each.
    other = taken(kernel, "docs/", lease_seconds=300)
    lapse(kernel, other["claim_id"])
    claims.upkeep(kernel, now())
    assert rows(kernel, "claim_id=?", other["claim_id"])[0]["release_reason"] == "lease_expired"
    expired = journal(kernel, "cardea.artifact.claim_expired")
    assert [e["data"]["claim_id"] for e in expired] == [old["claim_id"], other["claim_id"]]
    assert expired[1]["data"]["reason"] == "lease_expired"
    assert expired[1]["data"]["holder"] == "a1" and expired[1]["data"]["epoch"] == 1
    assert expired[1]["subject"] == "cardea/path/docs/"
    # Its holder presenting the old epoch gets claim_lost; re-claiming continues the epoch.
    assert release(kernel, old)[2] == "claim_lost"
    assert release(kernel, other)[2] == "claim_lost"
    again = taken(kernel, "docs/")
    assert again["epoch"] == 2 and again["claim_id"] != other["claim_id"]


def test_a_lapsed_claim_conflicts_with_nobody_and_is_not_renewed_by_a_re_acquire(
    kernel: Kernel,
) -> None:
    old = taken(kernel, "a.css", lease_seconds=300)
    lapse(kernel, old["claim_id"])
    # Even its own holder takes it afresh: a new claim at the next epoch.
    fresh = taken(kernel, "a.css")
    assert fresh["claim_id"] != old["claim_id"] and fresh["epoch"] == 2
    assert [r["release_reason"] for r in rows(kernel)] == ["lease_expired", None]


def test_the_tick_releases_a_bounded_batch(kernel: Kernel, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifact_claims, "SWEEP_LIMIT", 2)
    ids = [taken(kernel, f"f{n}.css", agent=f"a{1 + n % 2}")["claim_id"] for n in range(2)]
    ids += [taken(kernel, f"g{n}.css")["claim_id"] for n in range(3)]
    for claim_id in ids:
        lapse(kernel, claim_id)
    assert artifact_claims.sweep(kernel.database, kernel.runtime_id, now()) == 2
    assert artifact_claims.sweep(kernel.database, kernel.runtime_id, now()) == 2
    assert artifact_claims.sweep(kernel.database, kernel.runtime_id, now()) == 1
    assert rows(kernel, "released_at IS NULL") == []


# Renewal: an attempt start and a re-acquire, and nothing else


def test_an_attempt_start_extends_the_holders_live_claims_only(kernel: Kernel) -> None:
    mine = taken(kernel, "a.css", lease_seconds=300)
    long_lived = taken(kernel, "b.css", lease_seconds=7 * 24 * 3600)
    theirs = taken(kernel, "c.css", agent="a2", lease_seconds=300)
    gone = taken(kernel, "d.css", lease_seconds=300)
    lapse(kernel, gone["claim_id"])
    deadline = now() + timedelta(seconds=900)
    with kernel.database.engine.begin() as conn:
        claims.renew_for_attempt(conn, "a1", deadline)
    by_id = {r["claim_id"]: r for r in rows(kernel)}
    assert by_id[mine["claim_id"]]["lease_expires_at"] == stamp(deadline + timedelta(seconds=120))
    # A longer lease is never shortened; another holder's and a lapsed claim are untouched.
    assert by_id[long_lived["claim_id"]]["lease_expires_at"] == long_lived["expires_at"]
    assert by_id[theirs["claim_id"]]["lease_expires_at"] == theirs["expires_at"]
    assert by_id[gone["claim_id"]]["lease_expires_at"] < stamp(now())


def test_a_successful_run_with_progress_does_not_renew_an_artifact_claim(
    kernel: Kernel,
) -> None:
    """The record claims' progress rule is not tied to a claimed artifact, so it is not
    reused: only an attempt start and a re-acquire renew."""
    claim = taken(kernel, "a.css", lease_seconds=300)
    from test_claims import receipt

    with kernel.database.engine.begin() as conn:
        claims.renew_for_success(conn, "a1", now(), [receipt("coding.code.session")])
    assert rows(kernel)[0]["lease_expires_at"] == claim["expires_at"]
    # Claims calls themselves are coordination, not progress on any record.
    assert not claims.progressed([receipt("claims.acquire")], "items", "rec-1")


# Listing (anyone with read authority)


def test_list_shows_the_live_claims_that_overlap_a_key(kernel: Kernel) -> None:
    subtree = taken(kernel, "apps/web/")
    file = taken(kernel, "docs/readme.md", agent="a2")
    ended = taken(kernel, "old.css", agent="a2")
    release(kernel, ended, agent="a2")
    lapsed = taken(kernel, "late.css", agent="a2")
    lapse(kernel, lapsed["claim_id"])
    everything = listed(kernel, agent="a2")["claims"]
    assert [c["claim_id"] for c in everything] == [subtree["claim_id"], file["claim_id"]]
    first = everything[0]
    assert (first["holder"], first["kind"], first["key"], first["epoch"]) == (
        "a1",
        "path",
        "apps/web/",
        1,
    )
    assert first["idempotency_context"] == f"{subtree['claim_id']}.1"
    inside = listed(kernel, kind="path", repository="cardea", key="apps/web/static/x.css")
    assert [c["claim_id"] for c in inside["claims"]] == [subtree["claim_id"]]
    assert listed(kernel, kind="path", repository="cardea", key="apps/webhooks/")["claims"] == []
    assert [c["key"] for c in listed(kernel, holder="a2")["claims"]] == ["docs/readme.md"]
    assert [c["key"] for c in listed(kernel, kind="path")["claims"]] == [
        "apps/web/",
        "docs/readme.md",
    ]


def test_list_is_paged_and_bounded(kernel: Kernel) -> None:
    kernel.artifact_claims.max_per_holder = 8
    for n in range(5):
        taken(kernel, f"f{n}.css")
    page = listed(kernel, limit=2)
    assert [c["key"] for c in page["claims"]] == ["f0.css", "f1.css"]
    seen = list(page["claims"])
    while page["next_cursor"] is not None:
        page = listed(kernel, limit=2, cursor=page["next_cursor"])
        seen += page["claims"]
    assert [c["key"] for c in seen] == [f"f{n}.css" for n in range(5)]
    # The schema refuses a cursor that is not a number; a key needs its kind.
    refused_by_schema(kernel, "claims.list", {"cursor": "x1"})
    state, _, code, _ = call(kernel, "claims.list", {"key": "a.css"})
    assert (state, code) == ("failed", "claim_key_invalid")


def test_list_shows_a_repository_only_to_those_who_may_use_it(kernel: Kernel) -> None:
    taken(kernel, "a.css")
    call(
        kernel,
        "claims.acquire",
        {"repository": "other", "kind": "path", "key": "secret.css"},
        agent="a2",
        grants=(*MEMBER, "repo:other"),
    )
    taken(kernel, "design-system", "name")
    keys = [c["key"] for c in listed(kernel)["claims"]]
    assert keys == ["a.css", "design-system"]
    both = listed(kernel, grants=(*MEMBER, "repo:other"))["claims"]
    assert [c["key"] for c in both] == ["a.css", "secret.css", "design-system"]
    # Naming a repository without its grant is refused.
    state, _, code, _ = call(kernel, "claims.list", {"repository": "other"})
    assert (state, code) == ("failed", "task_grant_denied")


# The supervisor's force release (acceptance test 8)


def test_the_namespace_supervisor_force_releases_and_the_holder_is_fenced(
    kernel: Kernel,
) -> None:
    claim = taken(kernel, "apps/web/")
    state, output, _, _ = force(kernel, claim)
    assert state == "succeeded" and output is not None
    assert output["claim_id"] == claim["claim_id"] and output["previous_holder"] == "a1"
    (stored,) = rows(kernel)
    assert stored["released_at"] and stored["release_reason"] == "forced"
    # The holder is fenced; another principal takes the key at the next epoch.
    assert release(kernel, claim)[2] == "claim_lost"
    assert taken(kernel, "apps/web/", agent="a2")["epoch"] == 2
    (event,) = journal(kernel, "cardea.artifact.released")
    assert event["data"]["forced"] is True and event["data"]["reason"] == "forced"
    assert event["data"]["explanation"] == "holder unresponsive"
    assert event["data"]["previous_holder"] == "a1" and event["data"]["actor"] == "supervisor"
    # Forcing it again changes nothing.
    again = force(kernel, claim)
    assert again[0] == "succeeded" and again[1] is not None
    assert again[1]["released_at"] == output["released_at"]
    assert len(journal(kernel, "cardea.artifact.released")) == 1


def test_only_the_namespace_supervisor_may_force_release(kernel: Kernel) -> None:
    claim = taken(kernel, "a.css")
    # A member's `claims:acquire` does not carry it.
    state, _, code, _ = call(
        kernel, "claims.force_release", {"claim_id": claim["claim_id"], "reason": "x"}, agent="a2"
    )
    assert (state, code) == ("failed", "task_grant_denied")
    # Even with the grant, a task whose supervisor holds no `groups.manage` is refused.
    state, _, code, _ = force(kernel, claim, who="outsider")
    assert (state, code) == ("failed", "namespace_supervisor")
    assert rows(kernel)[0]["released_at"] is None
    # The supervisor's authority is read live.
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "DELETE FROM policies WHERE principal_id='supervisor' AND operation='groups.manage'"
        )
    assert force(kernel, claim)[2] == "namespace_supervisor"
    assert rows(kernel)[0]["released_at"] is None


def test_force_releasing_an_unknown_claim_is_refused(kernel: Kernel) -> None:
    assert force(kernel, {"claim_id": "ac-" + "0" * 32})[2] == "claim_not_found"


# Repository claims are host-wide; names belong to a namespace (review finding)


def path_claim(key: str | int, kind: str = "path") -> dict[str, Any]:
    return {"repository": "cardea", "kind": kind, "key": key}


def test_a_repositorys_claims_are_host_wide_and_a_names_are_the_namespaces(kernel: Kernel) -> None:
    held = taken(kernel, "apps/web/")
    taken(kernel, "agent/eng/rec-1", "branch")
    taken(kernel, 12, "change")
    # Another namespace, the same repository: every kind conflicts, by the same rule.
    for kind, key in (
        ("path", "apps/web/x.css"),
        ("path", "apps/web/"),
        ("branch", "agent/eng/rec-1"),
        ("change", 12),
    ):
        state, _, code, summary = elsewhere(kernel, "claims.acquire", path_claim(key, kind))
        assert (state, code) == ("failed", "artifact_claimed"), (kind, key)
        assert "a1" in summary
    assert elsewhere(kernel, "claims.acquire", path_claim("apps/webhooks/"))[0] == "succeeded"
    # A name is its namespace's: both may hold `design-system`, each in its own.
    taken(kernel, "design-system", "name")
    state, taken_there, _, _ = elsewhere(
        kernel, "claims.acquire", {"kind": "name", "key": "design-system"}
    )
    assert state == "succeeded" and taken_there is not None and taken_there["epoch"] == 1
    assert elsewhere(kernel, "claims.acquire", {"kind": "name", "key": "design-system"})[0] == (
        "succeeded"
    )
    namespaces = {
        (r["namespace"], r["kind"], r["key"]) for r in rows(kernel, "released_at IS NULL")
    }
    assert ("test", "path", "apps/web/") in namespaces
    assert {("test", "name", "design-system"), ("other", "name", "design-system")} <= namespaces
    # The holder's own namespace stays on the row, and in the journal.
    assert rows(kernel, "claim_id=?", held["claim_id"])[0]["namespace"] == "test"
    (event, *_) = journal(kernel, "cardea.artifact.claimed")
    assert event["source"] == "cardea://test"


def test_a_repository_keys_epoch_continues_across_namespaces(kernel: Kernel) -> None:
    first = taken(kernel, "a.css")
    assert release(kernel, first)[0] == "succeeded"
    state, second, _, _ = elsewhere(kernel, "claims.acquire", path_claim("a.css"))
    assert state == "succeeded" and second is not None and second["epoch"] == 2
    # The first holder's epoch is behind; it cannot even see the claim from its namespace.
    assert release(kernel, first)[2] == "claim_lost"
    assert release(kernel, second)[2] == "claim_not_found"
    # A name's epoch is its namespace's own.
    taken(kernel, "shared", "name")
    _, theirs, _, _ = elsewhere(kernel, "claims.acquire", {"kind": "name", "key": "shared"})
    assert theirs is not None and theirs["epoch"] == 1


def test_list_shows_every_namespaces_claims_of_a_repository_with_their_holder(
    kernel: Kernel,
) -> None:
    mine = taken(kernel, "apps/web/")
    taken(kernel, "design-system", "name")
    _, theirs, _, _ = elsewhere(kernel, "claims.acquire", path_claim("docs/"))
    state, output, _, _ = elsewhere(
        kernel,
        "claims.list",
        {"kind": "path", "repository": "cardea", "key": "apps/web/static/x.css"},
    )
    assert state == "succeeded" and output is not None
    (shown,) = output["claims"]
    assert (shown["claim_id"], shown["holder"], shown["namespace"]) == (
        mine["claim_id"],
        "a1",
        "test",
    )
    assert shown["expires_at"] == mine["expires_at"]
    # Unfiltered, the second namespace sees the repository's claims but not the first's names.
    _, everything, _, _ = elsewhere(kernel, "claims.list", {})
    assert everything is not None
    assert [(c["namespace"], c["key"]) for c in everything["claims"]] == [
        ("test", "apps/web/"),
        ("other", "docs/"),
    ]
    assert theirs is not None and everything["claims"][1]["claim_id"] == theirs["claim_id"]
    # Without the repository's grant, neither the claims nor the filter are open to it.
    state, output, _, _ = call(
        kernel, "claims.list", {}, namespace="other", agent="a2", grants=("claims:read",)
    )
    assert state == "succeeded" and output is not None and output["claims"] == []


def test_only_the_holders_namespace_may_take_a_claim_back(kernel: Kernel) -> None:
    claim = taken(kernel, "apps/web/")
    # The second namespace's supervisor holds every right there, and still finds no claim.
    state, _, code, _ = call(
        kernel,
        "claims.force_release",
        {"claim_id": claim["claim_id"], "reason": "in the way"},
        agent="a2",
        grants=(*MEMBER, "claims:force_release"),
        namespace="other",
    )
    assert (state, code) == ("failed", "claim_not_found")
    assert rows(kernel)[0]["released_at"] is None
    assert force(kernel, claim)[0] == "succeeded"
    assert taken(kernel, "apps/web/", agent="a2")["epoch"] == 2


def test_the_gate_reads_every_namespaces_claims() -> None:
    from cardea.service.operations import ClaimsGate

    spec = ClaimsGate(repository="/repository", branch="/branch", paths=True)
    arguments = {"repository": "cardea", "branch": "agent/eng/rec-1"}
    insert = (
        'INSERT INTO artifact_claims(claim_id,namespace,repository,kind,"key",holder,epoch,'
        "lease_expires_at,created_at) VALUES (?,?,'cardea',?,?,?,1,?,?)"
    )
    at = now()
    with_lease = stamp(at + timedelta(hours=1))
    import sqlalchemy as sa

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE artifact_claims (claim_id TEXT, namespace TEXT, repository TEXT, "
            'kind TEXT, "key" TEXT, holder TEXT, epoch INTEGER, lease_expires_at TEXT, '
            "created_at TEXT, released_at TEXT, release_reason TEXT, note TEXT)"
        )
        conn.exec_driver_sql(
            insert, ("c1", "other", "path", "apps/web/", "b", with_lease, stamp(at))
        )
        conn.exec_driver_sql(
            insert, ("c2", "other", "branch", "agent/eng/rec-1", "b", with_lease, stamp(at))
        )
        conn.exec_driver_sql(insert, ("c3", "test", "path", "docs/", "a", with_lease, stamp(at)))
        with pytest.raises(Fault) as refused:
            artifact_claims.gate(conn, "a", spec, arguments)
        assert refused.value.code == "artifact_claimed" and "b" in refused.value.message
        free = artifact_claims.gate(conn, "a", spec, {**arguments, "branch": "agent/eng/free"})
        assert free is not None
        ours = cast("list[dict[str, Any]]", free["ours"])
        theirs = cast("list[dict[str, Any]]", free["theirs"])
        assert [c["key"] for c in ours] == ["docs/"] and [c["key"] for c in theirs] == ["apps/web/"]
        assert theirs[0]["holder"] == "b"


def test_the_store_keeps_one_live_row_per_repository_key_across_namespaces(
    kernel: Kernel,
) -> None:
    taken(kernel, "a.css")
    taken(kernel, "shared", "name")
    insert = (
        'INSERT INTO artifact_claims(claim_id,namespace,repository,kind,"key",holder,epoch,'
        "lease_expires_at,created_at,released_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
    )
    at = stamp(now())
    taken_in_other = ("x1", "other", "cardea", "path", "a.css", "a2", 2, at, at, None)
    epoch_again = ("x2", "other", "cardea", "path", "a.css", "a2", 1, at, at, at)
    name_without_scope = ("x3", "other", "cardea", "name", "n", "a2", 1, at, at, None)
    path_without_repository = ("x4", "other", "", "path", "p", "a2", 1, at, at, None)
    for values in (taken_in_other, epoch_again, name_without_scope, path_without_repository):
        with pytest.raises(sa.exc.IntegrityError), kernel.database.engine.begin() as conn:
            conn.exec_driver_sql(insert, values)
    # A name of another namespace is another key.
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(insert, ("x5", "other", "", "name", "shared", "a2", 1, at, at, None))
    assert len(rows(kernel)) == 3


def test_a_whole_number_in_float_form_is_the_integer_and_any_other_is_refused(
    kernel: Kernel,
) -> None:
    claim = taken(kernel, "a.css", lease_seconds=3600.0)
    assert datetime.fromisoformat(claim["expires_at"]) - now() > timedelta(minutes=59)
    state, output, _, _ = call(kernel, "claims.list", {"limit": 1.0})
    assert state == "succeeded" and output is not None and len(output["claims"]) == 1
    # A fraction breaks the schema; nothing reaches the handler.
    refused_by_schema(
        kernel,
        "claims.acquire",
        {"repository": "cardea", "kind": "path", "key": "b", "lease_seconds": 3600.5},
    )
    refused_by_schema(kernel, "claims.list", {"limit": 2.5})
    # A change number is an integer or a string of digits, never a float.
    state, _, code, _ = acquire(kernel, 12.0, "change")
    assert (state, code) == ("failed", "claim_key_invalid")


# Journal events and receipts


def test_every_acquisition_release_and_expiry_is_a_journal_event(kernel: Kernel) -> None:
    path = taken(kernel, "apps/web/")
    name = taken(kernel, "design-system", "name", agent="a2")
    release(kernel, path)
    lapse(kernel, name["claim_id"])
    claims.upkeep(kernel, now())
    claimed = journal(kernel, "cardea.artifact.claimed")
    assert [(e["subject"], e["data"]["holder"], e["data"]["epoch"]) for e in claimed] == [
        ("cardea/path/apps/web/", "a1", 1),
        ("test/name/design-system", "a2", 1),
    ]
    first = claimed[0]
    assert first["specversion"] == "1.0" and first["type"] == "cardea.artifact.claimed"
    assert first["source"] == "cardea://test" and first["data"]["claim_id"] == path["claim_id"]
    (released,) = journal(kernel, "cardea.artifact.released")
    assert released["data"]["reason"] == "released" and released["data"]["holder"] == "a1"
    (expired,) = journal(kernel, "cardea.artifact.claim_expired")
    assert expired["subject"] == "test/name/design-system"
    assert expired["data"]["actor"] == kernel.runtime_id
    # The calls are receipted like any operation.
    with kernel.database.read() as conn:
        names = [
            r[0]
            for r in conn.exec_driver_sql(
                "SELECT json_extract(snapshot,'$.request.name') FROM operations "
                "ORDER BY json_extract(snapshot,'$.created_at')"
            )
        ]
    assert names.count("claims.acquire") == 2 and names.count("claims.release") == 1


def test_journal_triggers_may_read_artifact_events(kernel: Kernel) -> None:
    from cardea.service.journal import adapt

    taken(kernel, "a.css")
    with kernel.database.read() as conn:
        row = (
            conn.exec_driver_sql("SELECT * FROM events WHERE event_type='cardea.artifact.claimed'")
            .mappings()
            .one()
        )
        event, attributes = cast(Any, adapt(conn, row, kernel.runtime_id))
    assert event.type == "cardea.artifact.claimed" and event.subject == "cardea/path/a.css"
    assert attributes["actor"] == "a1"


# Interrupted calls reconcile from the store


def settled[T](awaited: Awaitable[T]) -> T:
    async def wait() -> T:
        return await awaited

    return asyncio.run(wait())


def context(receipt_id: str) -> OperationContext:
    return OperationContext("t", "test", receipt_id, now(), receipt_id)


def test_an_interrupted_call_reconciles_exactly_when_the_store_shows_its_receipt(
    kernel: Kernel,
) -> None:
    claim = taken(kernel, "a.css")
    acquired = rows(kernel)[0]["receipt_id"]
    reconcile = kernel.reconciler("claims.acquire")
    assert reconcile is not None and kernel.reconciler("claims.list") is None
    found = settled(reconcile({}, context(acquired)))
    assert found.applied and found.output == {
        "claim_id": claim["claim_id"],
        "epoch": 1,
        "expires_at": claim["expires_at"],
        "idempotency_context": claim["idempotency_context"],
    }
    assert not settled(reconcile({}, context("receipt-unknown"))).applied
    assert release(kernel, claim)[0] == "succeeded"
    given = rows(kernel)[0]["release_receipt_id"]
    for name in ("claims.release", "claims.force_release"):
        reconcile = kernel.reconciler(name)
        assert reconcile is not None
        done = settled(reconcile({}, context(given)))
        assert done.applied and done.output is not None
        assert done.output["claim_id"] == claim["claim_id"] and done.output["epoch"] == 1
        assert not settled(reconcile({}, context(acquired))).applied


def test_a_call_whose_receipt_is_no_longer_running_writes_nothing(kernel: Kernel) -> None:
    """Recovery marks an interrupted call uncertain; a late write must not land."""
    request = OperationTaskRequest.model_validate(
        {
            "request_id": "stale",
            "agent_id": "a1",
            "namespace": "test",
            "objective": "claim",
            "operation": "claims.acquire",
            "arguments": {"kind": "name", "key": "x"},
            "grants": ["objects.read", "objects.write", "claims:acquire"],
        }
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    late = OperationContext(task_id, "test", "receipt-gone", now(), "effect")
    with pytest.raises(OperationRejected) as refused:
        settled(kernel.handler("claims.acquire")({"kind": "name", "key": "x"}, late))
    assert refused.value.code == "stale_call" and rows(kernel) == []


# Restart (acceptance test 9)


def test_a_claim_taken_before_a_restart_is_still_held_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = build(tmp_path, monkeypatch)
    claim = taken(before, "apps/web/", lease_seconds=3600)
    before.database.close()
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    reopened = Database(tmp_path / "data")
    after = Kernel(reopened, cast(Authentication, Auth()), operations=Registry((), {}))
    try:
        state, _, code, summary = acquire(after, "apps/web/x.css", agent="a2")
        assert (state, code) == ("failed", "artifact_claimed") and "a1" in summary
        (shown,) = listed(after)["claims"]
        assert shown["claim_id"] == claim["claim_id"] and shown["epoch"] == 1
        assert release(after, claim)[0] == "succeeded"
        assert taken(after, "apps/web/x.css", agent="a2")["epoch"] == 1
    finally:
        reopened.close()


def test_the_store_allows_one_live_row_and_one_row_per_epoch(kernel: Kernel) -> None:
    taken(kernel, "a.css")
    insert = (
        'INSERT INTO artifact_claims(claim_id,namespace,repository,kind,"key",holder,epoch,'
        "lease_expires_at,created_at,released_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
    )
    at = stamp(now())
    key = ("test", "cardea", "path", "a.css", "a2")
    # A second live row for the key, and a second row at an epoch the key already has.
    for values in (("x1", *key, 2, at, at, None), ("x2", *key, 1, at, at, at)):
        with pytest.raises(sa.exc.IntegrityError), kernel.database.engine.begin() as conn:
            conn.exec_driver_sql(insert, values)
    with pytest.raises(sa.exc.IntegrityError), kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(insert, ("x3", *key, 0, at, at, at))
    assert len(rows(kernel)) == 1
