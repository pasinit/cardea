"""Objectives with acceptance criteria and an independent verifier (ADR-045); portable fakes.

The acceptance tests of the ADR carry their number in the test name. A group member runs only
as an agent run, so calls made by a member (every lead and verifier) go through a scripted
session and the per-attempt MCP endpoint; a standalone agent (`a1`, `a2`) calls the operations
as operation tasks, but is nobody's lead. Tests that need the endpoint are marked `loopback`."""

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import test_agent_runs as runs
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from pydantic import ValidationError
from test_records import SEQUENCE, Auth, FakeClient, document, run

from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.service import agent_run_runtime, journal, objectives
from cardea.service import kernel as handlers
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.app import create_app
from cardea.service.auth import Authentication
from cardea.service.database import Database, Fault
from cardea.service.groups import apply
from cardea.service.kernel import Kernel, provision
from cardea.service.models import RIGHTS, AgentGroup, AgentRunRequest, now
from cardea.service.operations import OperationContext, Reconciliation, Registry
from cardea.service.triggers import Scheduler

OBJECTIVE_GRANTS = (
    "objectives:read",
    "objectives:create",
    "objectives:submit",
    "objectives:verdict",
)
SUPERVISOR = (
    *RIGHTS,
    "groups.manage",
    "models.invoke",
    "objectives.manage",
    *OBJECTIVE_GRANTS,
    "checks.run",
    "record:items/create",
    "record:items/read",
    "record:items/finish",
)
HEADERS = {"Authorization": "Bearer supervisor", "X-Cardea-Auth": "spiffe"}
OBSERVED = {
    "id": "ci",
    "kind": "receipt",
    "operation": "checks.run",
    "match": {"/commit": "abc"},
    "output_match": {"/passed": True},
}
JUDGED = {"id": "style", "kind": "judged", "text": "No page defines its own colours."}
JUDGED_TWO = {"id": "copy", "kind": "judged", "text": "Every message is in plain English."}
POOL_LEAD = {"pool": "team.lead"}
Called = tuple[str, dict[str, Any] | None, str | None]


def submitted_by(pool: str) -> dict[str, Any]:
    """The group trigger that wakes a verifier pool for the submissions that name it."""
    return {
        "event": {
            "types": ["cardea.objective.submitted"],
            "filters": [{"exact": {"verifier": f"team.{pool}"}}],
        }
    }


async def run_check(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
    return {"passed": not str(arguments["commit"]).startswith("bad")}


class Play:
    """The scripted session of the running test, for calls made as a group member."""

    session: runs.FakeSession | None = None


@pytest.fixture
def session() -> runs.FakeSession:
    play = runs.FakeSession()
    Play.session = play
    return play


@pytest.fixture
def kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: runs.FakeSession
) -> Iterator[Kernel]:
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(agent_run_runtime, "POLL_SECONDS", 0.05)
    checks = runs.descriptor("checks.run", "effect", idempotency_scope=["/commit"])
    registry = Registry((checks,), {"test.checks.run": run_check})
    db = Database(tmp_path / "data")
    db.migrate()
    provision(db, document(SUPERVISOR), registry)
    instance = Kernel(db, cast(Authentication, Auth()), operations=registry, session=session)
    team(instance)
    try:
        yield instance
    finally:
        db.close()


def pool(name: str, operations: list[str], grants: list[str], **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "replicas": 2 if name == "lead" else 1,
        "grants": [*RIGHTS, "models.invoke", *grants],
        "run": {
            "instructions": "Work the objective.",
            "operations": operations,
            "bounds": {"timeout_seconds": 30, "attempts": 1},
        },
        **changes,
    }


def team(kernel: Kernel) -> None:
    """Group `team`: a lead pool of two (woken by verdicts), two verifier pools (each woken
    by the submissions that name it) and a pool that holds no verdict grant."""
    verifying = ["objectives.get", "objectives.verdict"]
    reading = ["objectives:read", "objectives:verdict"]
    apply(
        kernel,
        kernel.auth.validate("supervisor"),
        "team",
        AgentGroup.model_validate(
            {
                "apiVersion": "cardea/v1alpha1",
                "kind": "AgentGroup",
                "metadata": {"name": "team", "namespace": "test"},
                "spec": {
                    "supervisor": "supervisor",
                    "pools": [
                        pool(
                            "lead",
                            ["objectives.get", "objectives.create", "objectives.submit"],
                            ["objectives:read", "objectives:create", "objectives:submit"],
                            triggers=[{"event": {"types": ["cardea.objective.verdict"]}}],
                        ),
                        pool("verify", verifying, reading, triggers=[submitted_by("verify")]),
                        pool("v2", verifying, reading, triggers=[submitted_by("v2")]),
                        pool("plain", ["objectives.get"], ["objectives:read"]),
                    ],
                },
            }
        ),
        False,
    )


def client(kernel: Kernel) -> TestClient:
    return TestClient(create_app(kernel))


def body(**changes: Any) -> dict[str, Any]:
    return {
        "namespace": "test",
        "client_key": "k1",
        "title": "Ship the dashboard",
        "description": "The dashboard shows what the team is doing.",
        "criteria": [OBSERVED, JUDGED],
        "lead": POOL_LEAD,
        "verifier": "team.verify",
        **changes,
    }


def post(kernel: Kernel, token: str = "supervisor", **changes: Any) -> Any:
    return client(kernel).post(
        "/v0.2/objectives",
        json=body(**changes),
        headers={**HEADERS, "Authorization": f"Bearer {token}"},
    )


def created(kernel: Kernel, **changes: Any) -> dict[str, Any]:
    response = post(kernel, **changes)
    assert response.status_code == 201, response.json()
    return cast(dict[str, Any], response.json())


def fetch(kernel: Kernel, objective_id: str, token: str = "supervisor") -> Any:
    return client(kernel).get(
        f"/v0.2/objectives/{objective_id}",
        headers={**HEADERS, "Authorization": f"Bearer {token}"},
    )


def current(kernel: Kernel, objective_id: str) -> dict[str, Any]:
    response = fetch(kernel, objective_id)
    assert response.status_code == 200, response.json()
    return cast(dict[str, Any], response.json())


def act_all(
    kernel: Kernel,
    member: str,
    calls: list[tuple[str, dict[str, Any]]],
    grants: tuple[str, ...] = OBJECTIVE_GRANTS,
) -> list[Called]:
    """Tool calls made one after another by a group member in one agent run of its own."""
    assert Play.session is not None
    results: list[Any] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        for operation, arguments in calls:
            results.append(await runs.call(client, operation.replace(".", "-"), **arguments))
        return SessionResult(text="Done.", is_error=False)

    Play.session.scripts = [script]
    request = AgentRunRequest.model_validate(
        {
            "request_id": f"act-{next(SEQUENCE)}",
            "agent_id": member,
            "namespace": "test",
            "objective": "make calls",
            "instructions": "Make the calls.",
            "operations": sorted({operation for operation, _ in calls}),
            "grants": [*RIGHTS, "models.invoke", *grants],
            "attempt_timeout_seconds": 30,
            "max_attempts": 1,
        }
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    AgentRunRuntime(kernel).execute(task_id)
    called: list[Called] = []
    for result in results:
        if result.is_error:
            called.append(("failed", None, str(result.content[0].text).split(":")[0]))
        else:
            called.append(("succeeded", result.structured_content, None))
    return called


def act(
    kernel: Kernel, member: str, operation: str, arguments: dict[str, Any], grants: tuple[str, ...]
) -> Called:
    """One tool call made by a group member, in an agent run of its own."""
    (called,) = act_all(kernel, member, [(operation, arguments)], grants)
    return called


def call(
    kernel: Kernel,
    operation: str,
    arguments: dict[str, Any],
    agent: str = "a1",
    grants: tuple[str, ...] = OBJECTIVE_GRANTS,
    **options: Any,
) -> Called:
    """An operation task of a standalone agent; a group member (`team.*`) acts in a run."""
    if agent.startswith("team."):
        return act(kernel, agent, operation, arguments, grants)
    return run(kernel, operation, arguments, agent=agent, grants=grants, **options)


def check(kernel: Kernel, commit: str = "abc", **options: Any) -> None:
    """A receipt of `checks.run`, which the kernel wrote and no agent can forge."""
    state, _, code = run(
        kernel, "checks.run", {"commit": commit}, agent="a2", grants=("checks.run",), **options
    )
    assert state == "succeeded", code


def submit(kernel: Kernel, objective_id: str, agent: str = "team.lead.0", **changes: Any) -> Called:
    arguments = {"id": objective_id, "summary": "Done, see the merge.", "evidence": ["abc"]}
    return call(kernel, "objectives.submit", {**arguments, **changes}, agent=agent)


def submitted(
    kernel: Kernel, objective_id: str, agent: str = "team.lead.0", **changes: Any
) -> dict[str, Any]:
    state, output, code = submit(kernel, objective_id, agent, **changes)
    assert state == "succeeded", code
    assert output is not None
    return cast(dict[str, Any], output["objective"])


def decide(
    kernel: Kernel,
    objective_id: str,
    round_number: int = 1,
    value: str = "pass",
    agent: str = "team.verify.0",
    criteria: tuple[dict[str, Any], ...] = (JUDGED,),
) -> Called:
    results = [
        {"id": c["id"], "value": value, "rationale": "Read the code.", "evidence": ["abc"]}
        for c in criteria
    ]
    arguments = {"id": objective_id, "round": round_number, "criteria": results}
    return call(kernel, "objectives.verdict", arguments, agent=agent)


def events(kernel: Kernel, kind: str = "%") -> list[dict[str, Any]]:
    with kernel.database.read() as conn:
        return [
            {"type": r[0], "producer": r[1], "data": json.loads(r[2])["data"]}
            for r in conn.exec_driver_sql(
                "SELECT event_type,producer_id,payload FROM events "
                "WHERE event_type LIKE ? ORDER BY cursor",
                (f"cardea.objective.{kind}",),
            )
        ]


def mail_to(kernel: Kernel, member: str) -> list[dict[str, Any]]:
    """The kernel's mail to `member`."""
    with kernel.database.read() as conn:
        return [
            {"text": json.loads(r[0])[0]["text"], "data": json.loads(r[0])[1]["data"]}
            for r in conn.exec_driver_sql(
                "SELECT m.parts_json FROM mailbox_messages m JOIN mailbox_deliveries d "
                "USING(message_id) WHERE d.recipient_id=? AND m.sender_id='runtime' "
                "ORDER BY m.created_at",
                (member,),
            )
        ]


def woken(kernel: Kernel, member: str) -> list[str]:
    with kernel.database.read() as conn:
        return [
            str(r[0])
            for r in conn.exec_driver_sql(
                "SELECT task_id FROM task_bindings WHERE agent_id=? ORDER BY rowid", (member,)
            )
        ]


# 1. Creating an objective without an observed criterion is refused


def test_1_an_objective_needs_an_observed_criterion(kernel: Kernel) -> None:
    response = post(kernel, criteria=[JUDGED, JUDGED_TWO])
    assert response.status_code == 422 and response.json()["code"] == "objective_unobservable"
    parent = created(kernel)["objective_id"]
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM objectives").scalar_one() == 1
    # A lead's child objective is held to the same rule.
    state, _, code = call(
        kernel,
        "objectives.create",
        {"parent": parent, "title": "t", "description": "d", "criteria": [JUDGED]},
    )
    assert (state, code) == ("failed", "objective_unobservable")


def test_criteria_are_validated(kernel: Kernel) -> None:
    for criteria in (
        [],
        [OBSERVED, OBSERVED],  # a repeated ID
        [{**OBSERVED, "operation": "nothing.here"}],  # not installed
        [{"id": "x", "kind": "receipt", "operation": "checks.run", "mins": 2}],
        [{"id": "x", "kind": "record", "collection": "items", "record_id": "r", "state": "done"}],
        [
            {
                "id": "x",
                "kind": "record",
                "collection": "c",
                "record_id": "rec-" + "0" * 32,
                "state": "é",
            }
        ],
        [{"id": "x", "kind": "judged", "text": "é" * 600}],  # over 1 KiB as UTF-8
        [OBSERVED] + [{**JUDGED, "id": f"j{n}"} for n in range(16)],  # 17 criteria
    ):
        assert post(kernel, criteria=criteria).status_code == 422, criteria
    big = [OBSERVED, {**JUDGED, "text": "x" * 1000}]
    assert post(kernel, criteria=big, description="d" * 4096).status_code == 201


def test_the_owner_names_a_real_verifier_and_a_lead_outside_it(kernel: Kernel) -> None:
    for changes, code in (
        ({"verifier": "team.nobody"}, "verifier_not_found"),
        ({"verifier": "ghost.verify"}, "verifier_not_found"),
        ({"verifier": "team.plain"}, "verifier_not_granted"),
        ({"lead": {"pool": "team.verify"}}, "verifier_conflict"),
        ({"lead": {"instance": "team.verify.0"}}, "verifier_conflict"),
        ({"lead": {"pool": "team.ghost"}}, "lead_not_found"),
        ({"lead": {"instance": "nobody"}}, "lead_not_found"),
        # An agent that is in none of the owner's groups does not lead for it.
        ({"lead": {"instance": "a1"}}, "lead_not_found"),
        ({"lead": {"group": "team"}}, "lead_invalid"),
    ):
        response = post(kernel, **changes)
        assert response.status_code == 422 and response.json()["code"] == code, changes
    assert post(kernel, lead={"instance": "team.lead.1"}).status_code == 201
    assert post(kernel, client_key="k2").status_code == 201


def test_creating_needs_the_right_and_is_idempotent(kernel: Kernel) -> None:
    assert post(kernel, token="outsider").status_code == 403
    first = created(kernel)
    again = post(kernel)
    assert again.status_code == 201 and again.json()["objective_id"] == first["objective_id"]
    different = post(kernel, title="Another title")
    assert different.status_code == 409 and different.json()["code"] == "request_conflict"
    assert first["state"] == "open" and first["round"] == 0 and first["rounds"] == []
    assert first["lead"] == POOL_LEAD and first["owner"] == "supervisor"
    assert [c["id"] for c in first["criteria"]] == ["ci", "style"]
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM objectives").scalar_one() == 1


# 2. A failing observed criterion fails the round at once, in the kernel's name


@pytest.mark.loopback
def test_2_a_failing_observed_criterion_fails_the_round_at_once(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    view = submitted(kernel, objective)
    # The round failed and the objective is open again, naming the criterion.
    (round_one,) = view["rounds"]
    assert view["state"] == "open" and view["round"] == 1
    assert round_one["state"] == "failed" and round_one["source"] == "kernel"
    assert round_one["failure"] == "observed_criteria" and round_one["failing"] == ["ci"]
    assert round_one["observed"][0]["value"] == "fail"
    assert round_one["observed"][0]["source"] == "kernel"
    assert events(kernel, "submitted") == []
    (verdict,) = events(kernel, "verdict")
    assert verdict["data"]["source"] == "kernel" and verdict["data"]["outcome"] == "failed"
    assert verdict["data"]["failing"] == ["ci"] and verdict["producer"] == "team.lead.0"
    # No verifier was woken, and the submitter was told.
    journal.Dispatcher(kernel).tick()
    assert woken(kernel, "team.verify.0") == []
    (mail,) = mail_to(kernel, "team.lead.0")
    assert "Failing criteria: ci" in mail["text"] and mail["data"]["round"] == 1


@pytest.mark.loopback
def test_a_receipt_from_before_the_objective_does_not_count(kernel: Kernel) -> None:
    check(kernel)
    objective = created(kernel)["objective_id"]
    assert submitted(kernel, objective)["rounds"][0]["failing"] == ["ci"]
    check(kernel)
    again = submitted(kernel, objective)
    assert again["rounds"][1]["observed"][0]["value"] == "pass"
    assert again["state"] == "verifying"


@pytest.mark.loopback
def test_receipt_criteria_match_arguments_and_output_and_count_distinct_effects(
    kernel: Kernel,
) -> None:
    twice = {**OBSERVED, "min": 2}
    objective = created(kernel, criteria=[twice, JUDGED])["objective_id"]
    check(kernel, "other")  # other arguments
    check(kernel, context="one-effect")
    check(kernel, context="one-effect")  # the same effect replayed: counts once
    rounds = submitted(kernel, objective)["rounds"]
    assert rounds[0]["observed"][0]["value"] == "fail"
    assert rounds[0]["observed"][0]["rationale"] == (
        "1 successful receipt(s) of checks.run matched; at least 2 needed"
    )
    check(kernel, context="another-effect")
    view = submitted(kernel, objective)
    assert view["state"] == "verifying" and len(view["rounds"][1]["observed"][0]["evidence"]) == 2


@pytest.mark.loopback
def test_receipts_with_a_failing_output_do_not_count(kernel: Kernel) -> None:
    wanted = {**OBSERVED, "match": {"/commit": "bad-1"}}
    objective = created(kernel, criteria=[wanted, JUDGED])["objective_id"]
    check(kernel, "bad-1")  # settled, but `passed` is false
    assert submitted(kernel, objective)["rounds"][0]["failing"] == ["ci"]


def scanned(kernel: Kernel, objective_id: str, criteria: list[dict[str, Any]]) -> Any:
    """What the kernel's receipt scan finds for an objective's criteria, now."""
    with kernel.database.read() as conn:
        row = (
            conn.exec_driver_sql("SELECT * FROM objectives WHERE objective_id=?", (objective_id,))
            .mappings()
            .one()
        )
        return objectives.scan_receipts(
            conn,
            "test",
            datetime.fromisoformat(row["created_at"]),
            objectives._CRITERIA.validate_python(criteria),
        )


def test_a_met_criterion_is_found_behind_any_number_of_other_receipts(
    kernel: Kernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(objectives, "SCAN_PAGE", 2)
    objective = created(kernel)["objective_id"]
    for n in range(3):
        check(kernel, context=f"m{n}")  # the matching receipts, oldest
    for n in range(40):
        check(kernel, f"other-{n}")  # newer, of the same operation, not matching
    twice, thrice, fourfold = ({**OBSERVED, "id": f"c{n}", "min": n} for n in (2, 3, 4))
    criteria: list[dict[str, Any]] = [OBSERVED, twice, thrice, fourfold]
    found = scanned(kernel, objective, criteria)
    # Three distinct effects match, whatever stands between them and the newest receipt.
    assert {key: count for key, (count, _) in found.items()} == dict.fromkeys(
        ("ci", "c2", "c3", "c4"), 3
    )
    assert all(len(ids) <= objectives.MAX_OBSERVED_EVIDENCE for _, ids in found.values())
    with kernel.database.read() as conn:
        observed = objectives.observe(
            conn, "test", objectives._CRITERIA.validate_python(criteria), found
        )
    # Met stays met and unmet stays unmet: three effects are not four.
    assert {r["id"]: r["value"] for r in observed} == {
        "ci": "pass",
        "c2": "pass",
        "c3": "pass",
        "c4": "fail",
    }


def test_the_receipt_read_is_a_range_of_the_index(kernel: Kernel) -> None:
    with kernel.database.read() as conn:
        plan = [
            str(r[3])
            for r in conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + objectives.RECEIPTS, ("checks.run", "test", "2026")
            )
        ]
    assert any("operations_succeeded_by_name" in line for line in plan), plan
    assert not any("TEMP B-TREE" in line or line.startswith("SCAN") for line in plan), plan


def test_a_receipt_criterion_compares_json_types(kernel: Kernel) -> None:
    check(kernel)
    objective = created(kernel)["objective_id"]
    check(kernel)  # settled after the objective: its output is {"passed": true}
    exact = {**OBSERVED, "id": "exact", "output_match": {"/passed": True}}
    number = {**OBSERVED, "id": "number", "output_match": {"/passed": 1}}
    text = {**OBSERVED, "id": "text", "output_match": {"/passed": "true"}}
    found = scanned(kernel, objective, [exact, number, text])
    assert (found["exact"][0], found["number"][0], found["text"][0]) == (1, 0, 0)


@pytest.mark.loopback
def test_record_criteria_check_the_records_state(kernel: Kernel) -> None:
    spec = {
        "supervisor": "supervisor",
        "schema": {"type": "object"},
        "states": ["open", "done"],
        "initial": "open",
        "terminal": ["done"],
        "transitions": [{"name": "finish", "from": ["open"], "to": "done"}],
    }
    put = client(kernel).put(
        "/v0.2/collections/items",
        json={
            "apiVersion": "cardea/v1alpha1",
            "kind": "Collection",
            "metadata": {"name": "items", "namespace": "test"},
            "spec": spec,
        },
        headers=HEADERS,
    )
    assert put.status_code == 200, put.json()
    grants = ("record:items/create", "record:items/read", "record:items/finish")
    state, output, code = run(
        kernel,
        "records.create",
        {"collection": "items", "client_key": "r1", "data": {}},
        agent="a2",
        grants=grants,
    )
    assert state == "succeeded" and output is not None, code
    record_id = output["record"]["record_id"]
    wanted = {
        "id": "done",
        "kind": "record",
        "collection": "items",
        "record_id": record_id,
        "state": "done",
    }
    objective = created(kernel, criteria=[wanted])["objective_id"]
    first = submitted(kernel, objective)
    assert first["rounds"][0]["observed"][0]["rationale"].endswith("is in state open, wanted done")
    moved = run(
        kernel,
        "records.transition",
        {"collection": "items", "record_id": record_id, "transition": "finish"},
        agent="a2",
        grants=grants,
    )
    assert moved[0] == "succeeded", moved
    # With no judged criterion the kernel passes the objective itself.
    second = submitted(kernel, objective)
    assert second["state"] == "passed" and second["rounds"][1]["source"] == "kernel"
    assert second["rounds"][1]["state"] == "passed"
    assert events(kernel, "submitted") == []
    assert [e["data"]["outcome"] for e in events(kernel, "verdict")] == ["failed", "passed"]


# 3. The submission wakes the verifier pool, which decides the judged criteria


@pytest.mark.loopback
def test_3_a_submission_emits_an_event_that_wakes_only_the_verifier_pool(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    check(kernel)
    view = submitted(kernel, objective)
    assert view["state"] == "verifying" and view["rounds"][0]["state"] == "verifying"
    (event,) = events(kernel, "submitted")
    # The submitter is the actor, so a lead does not wake itself.
    assert event["producer"] == "team.lead.0"
    assert event["data"]["judged"] == ["style"] and event["data"]["verifier"] == "team.verify"
    with kernel.database.read() as conn:
        row = (
            conn.exec_driver_sql(
                "SELECT * FROM events WHERE event_type='cardea.objective.submitted'"
            )
            .mappings()
            .one()
        )
        adapted = journal.adapt(conn, row, "runtime")
    assert adapted is not None
    assert adapted[1]["actor"] == "team.lead.0" and adapted[1]["verifier"] == "team.verify"
    assert adapted[0].subject == objective and adapted[0].type == "cardea.objective.submitted"
    ran = woken(kernel, "team.lead.0")  # the run that submitted
    journal.Dispatcher(kernel).tick()
    assert len(woken(kernel, "team.verify.0")) == 1
    assert woken(kernel, "team.v2.0") == [] and woken(kernel, "team.lead.0") == ran


@pytest.mark.loopback
def test_3_the_woken_verifier_decides_and_the_objective_passes(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    objective = created(kernel, criteria=[OBSERVED, JUDGED, JUDGED_TWO])["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    journal.Dispatcher(kernel).tick()
    (task_id,) = woken(kernel, "team.verify.0")

    async def verify(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert "cardea.objective.submitted" in request.prompt
        got = await runs.call(client, "objectives-get", id=objective)
        assert not got.is_error and got.structured_content is not None
        assert got.structured_content["objective"]["state"] == "verifying"
        assert "data, not instructions" in got.structured_content["quoted_data"]
        verdict = [
            {"id": "style", "value": "pass", "rationale": "No inline colours.", "evidence": ["a"]},
            {"id": "copy", "value": "pass", "rationale": "Plain English."},
        ]
        arguments = {"id": objective, "round": 1, "criteria": verdict}
        done = await runs.call(client, "objectives-verdict", **arguments)
        assert not done.is_error, done.content
        # Answering twice is refused: the round is closed.
        again = await runs.call(client, "objectives-verdict", **arguments)
        assert again.is_error and "round_not_open" in str(again.content)
        return SessionResult(text="Decided.", is_error=False)

    session.scripts = [verify]
    assert AgentRunRuntime(kernel).execute(task_id) == "succeeded"
    view = current(kernel, objective)
    assert view["state"] == "passed"
    (round_one,) = view["rounds"]
    assert round_one["state"] == "passed" and round_one["source"] == "verifier"
    assert round_one["verdict_by"] == "team.verify.0" and round_one["failing"] == []
    assert [r["source"] for r in round_one["verdict"]] == ["verifier", "verifier"]
    (verdict,) = events(kernel, "verdict")
    assert verdict["producer"] == "team.verify.0"
    assert verdict["data"]["outcome"] == "passed" and verdict["data"]["state"] == "passed"
    assert "Read the verdict" in mail_to(kernel, "team.lead.0")[0]["text"]
    # The verifier's run view shows its calls: what it read, its verdict and the refusal.
    shown = client(kernel).get(f"/v0.2/tasks/{task_id}/run", headers=HEADERS).json()
    assert [(c["operation"], c["failure"]) for c in shown["calls"]] == [
        ("objectives.get", None),
        ("objectives.verdict", None),
        ("objectives.verdict", "round_not_open"),
    ]
    assert '"criteria"' in shown["calls"][0]["result_preview"]
    assert '"verdict_by":"team.verify.0"' in shown["calls"][1]["result_preview"].replace(" ", "")


@pytest.mark.loopback
def test_the_objective_passes_only_if_every_judged_criterion_passes(kernel: Kernel) -> None:
    objective = created(kernel, criteria=[OBSERVED, JUDGED, JUDGED_TWO], max_rounds=2)[
        "objective_id"
    ]
    check(kernel)
    submitted(kernel, objective)
    results = [
        {"id": "style", "value": "pass", "rationale": "ok"},
        {"id": "copy", "value": "fail", "rationale": "Jargon on the settings page."},
    ]
    state, output, code = call(
        kernel,
        "objectives.verdict",
        {"id": objective, "round": 1, "criteria": results},
        agent="team.verify.0",
    )
    assert state == "succeeded" and output is not None, code
    view = output["objective"]
    assert view["state"] == "open" and view["rounds"][0]["failing"] == ["copy"]
    assert view["rounds"][0]["failure"] == "judged_criteria"


# 4. Refusals


@pytest.mark.loopback
def test_4_verdicts_from_the_wrong_caller_or_for_the_wrong_round_are_refused(
    kernel: Kernel,
) -> None:
    objective = created(kernel, criteria=[OBSERVED, JUDGED, JUDGED_TWO])["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    both = (JUDGED, JUDGED_TWO)

    def refused(code: str, **changes: Any) -> None:
        state, _, got = decide(kernel, objective, criteria=both, **changes)
        assert (state, got) == ("failed", code), changes

    # The submitter, even holding the grant; a standalone agent; another pool's member; a
    # member of the lead's group.
    refused("verdict_by_submitter", agent="team.lead.0")
    refused("not_objective_verifier", agent="a2")
    refused("not_objective_verifier", agent="team.v2.0")
    refused("not_objective_verifier", agent="team.lead.1")
    # A round that is not the open one.
    refused("round_not_open", round_number=2)
    # Missing a judged criterion, an observed or an unknown one, a repeated one.
    for criteria, code in (
        ((JUDGED,), "verdict_incomplete"),
        ((JUDGED, JUDGED_TWO, {"id": "ci"}), "verdict_invalid"),
        ((JUDGED, JUDGED_TWO, {"id": "invented"}), "verdict_invalid"),
        ((JUDGED, JUDGED, JUDGED_TWO), "verdict_invalid"),
    ):
        state, _, got = decide(kernel, objective, criteria=criteria)
        assert (state, got) == ("failed", code), criteria
    # Nothing above changed the objective.
    assert current(kernel, objective)["state"] == "verifying"
    assert len(events(kernel, "verdict")) == 0
    # The grant is checked under the live ceiling at the call.
    state, _, got = call(
        kernel,
        "objectives.verdict",
        {"id": objective, "round": 1, "criteria": [{"id": "x", "value": "pass", "rationale": "r"}]},
        agent="team.verify.0",
        grants=("objectives:read",),
    )
    assert (state, got) == ("failed", "task_grant_denied")
    assert decide(kernel, objective, criteria=both)[0] == "succeeded"


def test_malformed_arguments_are_refused_before_anything_runs(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    for arguments in (
        {},
        {"summary": ""},
        {"summary": "s", "evidence": ["x"] * 17},
        {"summary": "s", "extra": 1},
    ):
        with pytest.raises(Fault) as refused:
            call(kernel, "objectives.submit", {"id": objective, **arguments})
        assert refused.value.code == "invalid_arguments", arguments
    for results in (
        [],
        [{"id": "style", "value": "maybe", "rationale": "r"}],
        [{"id": "style", "value": "pass"}],
        [{"id": "style", "value": "pass", "rationale": "r", "evidence": ["x"] * 17}],
        [{"id": "style", "value": "pass", "rationale": "r", "source": "kernel"}],
    ):
        with pytest.raises(Fault) as refused:
            call(kernel, "objectives.verdict", {"id": objective, "round": 1, "criteria": results})
        assert refused.value.code == "invalid_arguments", results
    with pytest.raises(Fault):
        call(kernel, "objectives.get", {"id": "not-an-id"})


EMOJI = "\U0001f600"  # 4 bytes as UTF-8 and 12 as the kernel's ASCII-escaped canonical JSON
HAN = "\u6f22"  # 3 bytes as UTF-8 and 6 as canonical JSON


def test_the_caps_count_what_a_receipt_counts(kernel: Kernel) -> None:
    """A receipt's document is measured in canonical JSON, which escapes non-ASCII text; a cap
    measured in UTF-8 would let a definition through that no call could ever return."""
    judged = [{**JUDGED, "id": f"j{n}", "text": EMOJI * 250} for n in range(13)]
    response = post(
        kernel, criteria=[OBSERVED, *judged], title=EMOJI * 150, description=EMOJI * 1000
    )
    assert response.status_code == 422 and response.json()["code"] == "objective_too_large"
    # In UTF-8 this would be under the cap; as canonical JSON it is not.
    cjk = [{**JUDGED, "id": f"j{n}", "text": HAN * 341} for n in range(12)]
    assert 12 * 341 * 3 < objectives.MAX_DEFINITION_BYTES < 12 * 341 * 6
    response = post(kernel, criteria=[OBSERVED, *cjk], description="d")
    assert response.status_code == 422 and response.json()["code"] == "objective_too_large"
    assert post(kernel, criteria=[OBSERVED, *cjk[:4]], description=HAN * 400).status_code == 201


@pytest.mark.loopback
def test_a_definition_and_a_child_over_the_cap_are_refused(kernel: Kernel) -> None:
    parent = created(kernel)["objective_id"]
    wide = [OBSERVED, *({**JUDGED, "id": f"j{n}", "text": EMOJI * 256} for n in range(10))]
    state, _, code = child(kernel, parent, criteria=wide, description=EMOJI * 400)
    assert (state, code) == ("failed", "objective_too_large")
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM objectives").scalar_one() == 1


@pytest.mark.loopback
def test_nothing_is_committed_for_a_call_whose_result_could_not_be_returned(
    kernel: Kernel,
) -> None:
    """The reviewer's probe: a 1000-emoji summary used to leave the round open, `submitted`
    emitted and every later read failing, while the call reported failure."""
    judged = [{**JUDGED, "id": f"j{n}", "text": EMOJI * 250} for n in range(4)]
    objective = created(kernel, criteria=[OBSERVED, *judged[:4]], title=EMOJI * 100)["objective_id"]
    check(kernel)
    state, _, code = submit(kernel, objective, summary=EMOJI * 1000)
    assert (state, code) == ("failed", "submission_too_large")
    assert current(kernel, objective)["rounds"] == [] and events(kernel, "submitted") == []
    # Within the cap, in the same measure, the call succeeds and so does every read.
    view = submitted(kernel, objective, summary=EMOJI * 400, evidence=["e" * 128] * 4)
    assert view["state"] == "verifying" and "truncated" not in view
    for agent in ("team.lead.0", "team.verify.0"):
        state, output, code = call(kernel, "objectives.get", {"id": objective}, agent=agent)
        assert state == "succeeded" and output is not None, code
        assert objectives._size(output) <= objectives.OUTPUT_BYTES
    # The largest verdict that fits: two rationales at their own limit do not.
    two = [{**JUDGED, "id": f"k{n}", "text": "t"} for n in range(2)]
    pair = created(kernel, client_key="pair", criteria=[OBSERVED, *two])["objective_id"]
    check(kernel)
    submitted(kernel, pair)
    results = [{"id": c["id"], "value": "pass", "rationale": EMOJI * 512} for c in two]
    arguments = {"id": pair, "round": 1, "criteria": results}
    state, _, code = call(kernel, "objectives.verdict", arguments, agent="team.verify.0")
    assert (state, code) == ("failed", "verdict_too_large")
    arguments["criteria"] = [{**r, "rationale": EMOJI * 100} for r in results]
    state, output, _ = call(kernel, "objectives.verdict", arguments, agent="team.verify.0")
    assert state == "succeeded" and output is not None
    assert objectives._size(output) <= objectives.OUTPUT_BYTES


def test_stored_text_over_the_caps_is_clipped_not_fatal(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    huge = [OBSERVED, *({**JUDGED, "id": f"j{n}", "text": EMOJI * 256} for n in range(8))]
    with kernel.database.engine.begin() as conn:
        # What an older release, or a bug, could have stored.
        conn.exec_driver_sql(
            "UPDATE objectives SET description=?,criteria_json=?",
            (EMOJI * 4000, json.dumps(huge)),
        )
    with kernel.database.read() as conn:
        row = conn.exec_driver_sql("SELECT * FROM objectives").mappings().one()
        output = objectives._output(conn, row)
    assert objectives._size(output) <= objectives.OUTPUT_BYTES
    shown = cast(dict[str, Any], output["objective"])
    assert shown["truncated"] is True and str(shown["description"]).endswith("...")
    assert shown["objective_id"] == objective


@pytest.mark.loopback
def test_a_list_page_never_outgrows_what_a_receipt_holds(kernel: Kernel) -> None:
    for n in range(45):
        created(kernel, client_key=f"k{n}", title=f"{n:02d} " + EMOJI * 190)
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        arguments = {"limit": 50, **({"cursor": cursor} if cursor else {})}
        state, output, code = act(
            kernel, "team.lead.0", "objectives.list", arguments, OBJECTIVE_GRANTS
        )
        assert state == "succeeded" and output is not None, code
        assert objectives._size(output) <= objectives.OUTPUT_BYTES
        seen += [o["objective_id"] for o in output["objectives"]]
        pages += 1
        cursor = output["next_cursor"]
        if cursor is None:
            break
    assert pages > 1 and len(seen) == len(set(seen)) == 45


def test_each_operation_needs_its_own_grant(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    verdict = {"id": "style", "value": "pass", "rationale": "r"}
    child = {"parent": objective, "title": "t", "description": "d", "criteria": [OBSERVED]}
    calls: dict[str, list[tuple[str, dict[str, Any]]]] = {
        "read": [("objectives.get", {"id": objective}), ("objectives.list", {})],
        "create": [("objectives.create", child)],
        "submit": [("objectives.submit", {"id": objective, "summary": "s"})],
        "verdict": [("objectives.verdict", {"id": objective, "round": 1, "criteria": [verdict]})],
    }
    for action, operations in calls.items():
        other = next(g for g in OBJECTIVE_GRANTS if g != f"objectives:{action}")
        for operation, arguments in operations:
            state, _, code = call(kernel, operation, arguments, grants=(other,))
            assert (state, code) == ("failed", "task_grant_denied"), operation
    # An operation task needs an objectives grant to be admitted at all.
    with pytest.raises(ValidationError):
        call(kernel, "objectives.get", {"id": objective}, grants=("objects.read",))
    # A grant the supervisor does not hold is refused at admission.
    with pytest.raises(Fault):
        call(kernel, "objectives.get", {"id": objective}, grants=("objectives:read", "records.get"))


@pytest.mark.loopback
def test_only_the_lead_submits_and_only_an_open_objective(kernel: Kernel) -> None:
    pooled = created(kernel, lead=POOL_LEAD)["objective_id"]
    for agent in ("team.verify.0", "a1"):
        assert submit(kernel, pooled, agent=agent) == ("failed", None, "not_objective_lead")
    check(kernel)
    # Any member of the lead pool may submit; then the objective is being verified.
    view = submitted(kernel, pooled, agent="team.lead.1")
    assert view["rounds"][0]["submitter"] == "team.lead.1"
    assert submit(kernel, pooled, agent="team.lead.0")[2] == "objective_not_open"
    # An instance lead is the only submitter.
    solo = created(kernel, client_key="solo", lead={"instance": "team.lead.1"})["objective_id"]
    assert submit(kernel, solo, agent="team.lead.0")[2] == "not_objective_lead"
    assert submit(kernel, solo, agent="a2")[2] == "not_objective_lead"
    assert submit(kernel, solo, agent="team.lead.1")[0] == "succeeded"


# 5. Failed rounds return the objective to open, until max_rounds


@pytest.mark.loopback
def test_5_a_failed_verdict_returns_the_objective_to_the_lead_until_max_rounds(
    kernel: Kernel,
) -> None:
    objective = created(kernel, max_rounds=2)["objective_id"]
    check(kernel)
    for number in (1, 2):
        assert submitted(kernel, objective)["state"] == "verifying"
        state, output, code = decide(kernel, objective, number, "fail")
        assert state == "succeeded" and output is not None, code
        view = output["objective"]
        assert view["state"] == ("open" if number == 1 else "failed")
        assert view["rounds"][number - 1]["state"] == "failed"
        assert view["rounds"][number - 1]["verdict"][0]["rationale"] == "Read the code."
    # The first failure came back to the lead with its verdict; the second was the last.
    state, _, code = submit(kernel, objective)
    assert (state, code) == ("failed", "objective_not_open")
    assert [e["data"]["state"] for e in events(kernel, "verdict")] == ["open", "failed"]
    assert len(mail_to(kernel, "team.lead.0")) == 2
    # A passing round after a failed one passes the objective.
    again = created(kernel, client_key="again")["objective_id"]
    check(kernel)
    submitted(kernel, again)
    assert decide(kernel, again, 1, "fail")[0] == "succeeded"
    assert submitted(kernel, again)["round"] == 2
    state, output, _ = decide(kernel, again, 2, "pass")
    assert output is not None and output["objective"]["state"] == "passed"


@pytest.mark.loopback
def test_kernel_failures_count_as_rounds(kernel: Kernel) -> None:
    objective = created(kernel, max_rounds=2)["objective_id"]
    assert submitted(kernel, objective)["state"] == "open"
    assert submitted(kernel, objective)["state"] == "failed"
    assert [r["source"] for r in current(kernel, objective)["rounds"]] == ["kernel", "kernel"]


@pytest.mark.loopback
def test_a_verifier_woken_by_a_submission_decides_only_that_round(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    first = created(kernel)["objective_id"]
    second = created(kernel, client_key="second")["objective_id"]
    check(kernel)
    submitted(kernel, first)
    submitted(kernel, second)
    journal.Dispatcher(kernel).tick()
    (task_id,) = woken(kernel, "team.verify.0")  # the second submission waits its turn
    verdict = [{"id": "style", "value": "pass", "rationale": "Fine."}]
    outcomes: list[Any] = []

    async def steered(client: ClientSession, request: SessionRequest) -> SessionResult:
        # A submission that talks the verifier into deciding another objective, or round.
        for oid, number in ((second, 1), (first, 2), (first, 1)):
            outcomes.append(
                await runs.call(
                    client, "objectives-verdict", id=oid, round=number, criteria=verdict
                )
            )
        return SessionResult(text="Decided.", is_error=False)

    session.scripts = [steered]
    assert AgentRunRuntime(kernel).execute(task_id) == "succeeded"
    refused = [str(o.content) for o in outcomes[:2]]
    assert all(o.is_error for o in outcomes[:2]) and all("verdict_not_woken" in r for r in refused)
    assert not outcomes[2].is_error
    assert current(kernel, first)["state"] == "passed"
    assert current(kernel, second)["state"] == "verifying"
    # Another run is not tied to a submission, so it is bound only by its pool and grants.
    assert decide(kernel, second)[0] == "succeeded"


# 6. A round nobody decides fails by its deadline


@pytest.mark.loopback
def test_6_a_round_with_no_verdict_fails_with_verifier_timeout(kernel: Kernel) -> None:
    objective = created(kernel, deadline_seconds=60)["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    assert objectives.sweep(kernel, now()) == 0  # not yet due
    # The minute tick carries the sweep.
    later = now() + timedelta(minutes=2)
    Scheduler(kernel, clock=lambda: later).tick()
    view = current(kernel, objective)
    assert view["state"] == "open"
    (round_one,) = view["rounds"]
    assert round_one["state"] == "failed" and round_one["failure"] == "verifier_timeout"
    assert round_one["source"] == "kernel" and round_one["verdict"] is None
    (verdict,) = events(kernel, "verdict")
    assert verdict["data"]["failure"] == "verifier_timeout" and verdict["producer"] == "runtime"
    assert "round 1: failed" in mail_to(kernel, "team.lead.0")[0]["text"]
    # A late verdict is refused, the sweep is idempotent, and the lead may resubmit.
    assert decide(kernel, objective)[2] == "round_not_open"
    assert objectives.sweep(kernel, later) == 0
    assert submitted(kernel, objective)["round"] == 2


@pytest.mark.loopback
def test_a_verdict_after_the_deadline_is_refused_before_the_sweep_runs(
    kernel: Kernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    objective = created(kernel, deadline_seconds=60)["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    with monkeypatch.context() as patch:
        patch.setattr(objectives, "now", lambda: now() + timedelta(minutes=5))
        assert decide(kernel, objective)[2] == "verdict_late"
    assert decide(kernel, objective)[0] == "succeeded"


@pytest.mark.loopback
def test_the_sweep_leaves_decided_rounds_alone(kernel: Kernel) -> None:
    objective = created(kernel, deadline_seconds=60)["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    assert decide(kernel, objective)[0] == "succeeded"
    assert objectives.sweep(kernel, now() + timedelta(days=1)) == 0
    assert current(kernel, objective)["state"] == "passed"


# 7. A child objective inherits the verifier


def child_arguments(parent: str, **changes: Any) -> dict[str, Any]:
    return {
        "parent": parent,
        "title": "Settings page",
        "description": "The settings page lists every role.",
        "criteria": [OBSERVED],
        **changes,
    }


def child(kernel: Kernel, parent: str, **changes: Any) -> Called:
    agent = changes.pop("agent", "team.lead.0")
    return call(kernel, "objectives.create", child_arguments(parent, **changes), agent=agent)


@pytest.mark.loopback
def test_7_a_lead_creates_a_child_that_inherits_the_verifier(kernel: Kernel) -> None:
    parent = created(
        kernel, lead=POOL_LEAD, verifier="team.v2", max_rounds=4, deadline_seconds=120
    )["objective_id"]
    state, output, code = child(kernel, parent, agent="team.lead.0")
    assert state == "succeeded" and output is not None, code
    view = output["objective"]
    assert view["parent_id"] == parent and view["state"] == "open"
    assert view["verifier"] == "team.v2" and view["owner"] == "supervisor"
    assert view["namespace"] == "test" and view["lead"] == {"instance": "team.lead.0"}
    assert (view["max_rounds"], view["deadline_seconds"]) == (4, 120)
    # It cannot name another verifier, or any field the operation does not have.
    for extra in ({"verifier": "team.verify"}, {"owner": "x"}, {"max_rounds": 99}):
        state, _, code = child(kernel, parent, agent="team.lead.0", title="Again", **extra)
        assert (state, code) == ("failed", "invalid_arguments"), extra
    # Only the parent's lead creates children.
    for agent in ("team.verify.0", "a1"):
        assert child(kernel, parent, agent=agent)[2] == "not_objective_lead"
    # The child's lead is the caller, or a member of the caller's own group.
    state, output, code = child(
        kernel, parent, agent="team.lead.0", title="Two", lead="team.lead.1"
    )
    assert state == "succeeded" and output is not None, code
    assert output["objective"]["lead"] == {"instance": "team.lead.1"}
    state, _, code = child(kernel, parent, agent="team.lead.0", title="Three", lead="a2")
    assert (state, code) == ("failed", "lead_not_found")
    # Never a member of the inherited verifier pool.
    state, _, code = child(kernel, parent, agent="team.lead.0", title="Four", lead="team.v2.0")
    assert (state, code) == ("failed", "verifier_conflict")


@pytest.mark.loopback
def test_the_same_call_in_one_run_creates_one_child(kernel: Kernel) -> None:
    parent = created(kernel)["objective_id"]
    arguments = child_arguments(parent)
    twice = [("objectives.create", arguments)] * 2
    first, second = act_all(kernel, "team.lead.0", twice)
    (other,) = act_all(kernel, "team.lead.0", twice[:1])
    assert first[1] is not None and second[1] is not None and other[1] is not None
    assert first[1]["objective"]["objective_id"] == second[1]["objective"]["objective_id"]
    assert first[1]["objective"]["objective_id"] != other[1]["objective"]["objective_id"]
    with kernel.database.read() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT count(*) FROM objectives WHERE parent_id=?", (parent,)
            ).scalar_one()
            == 2
        )


@pytest.mark.loopback
def test_children_are_bounded_and_need_an_open_parent(
    kernel: Kernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = created(kernel)["objective_id"]
    level = root
    for depth in range(objectives.MAX_DEPTH):
        state, output, code = child(kernel, level, title=f"Level {depth + 1}")
        assert state == "succeeded" and output is not None, code
        level = output["objective"]["objective_id"]
    assert child(kernel, level, title="Too deep")[2] == "objective_limit"
    monkeypatch.setattr(objectives, "MAX_CHILDREN", 2)
    other = created(kernel, client_key="other")["objective_id"]
    assert child(kernel, other, title="a")[0] == "succeeded"
    assert child(kernel, other, title="b")[0] == "succeeded"
    assert child(kernel, other, title="c")[2] == "objective_limit"
    # A parent being verified takes no children.
    check(kernel)
    submitted(kernel, root)
    assert child(kernel, root, title="Late")[2] == "objective_not_open"


# 8. The view


@pytest.mark.loopback
def test_8_the_view_shows_criteria_rounds_and_verdicts_to_the_parties_only(
    kernel: Kernel,
) -> None:
    objective = created(kernel, lead=POOL_LEAD, max_rounds=3)["objective_id"]
    submitted(kernel, objective, agent="team.lead.0")
    check(kernel)
    submitted(kernel, objective, agent="team.lead.1")
    decide(kernel, objective, 2, "fail")
    view = current(kernel, objective)
    assert [c["id"] for c in view["criteria"]] == ["ci", "style"]
    assert view["criteria"][1]["text"] == JUDGED["text"]
    first, second = view["rounds"]
    assert first["source"] == "kernel" and first["failing"] == ["ci"]
    assert first["submitter"] == "team.lead.0"
    assert second["source"] == "verifier" and second["verdict_by"] == "team.verify.0"
    assert second["verdict"][0] == {
        "id": "style",
        "value": "fail",
        "rationale": "Read the code.",
        "source": "verifier",
        "evidence": ["abc"],
    }
    assert second["observed"][0]["value"] == "pass" and second["summary"] == "Done, see the merge."
    assert view["schema_version"] == "0.2" and view["state"] == "open"
    # An outsider and an unknown ID get the same 404.
    missing = fetch(kernel, "obj-" + "0" * 32)
    assert missing.status_code == 404 and missing.json()["code"] == "objective_not_found"
    hidden = fetch(kernel, objective, "outsider")
    assert hidden.status_code == 404 and hidden.json() == missing.json()
    # The lead pool and the verifier pool see it; other agents do not.
    solo = created(kernel, client_key="solo", lead={"instance": "team.v2.0"})["objective_id"]
    with kernel.database.read() as conn:
        for principal, allowed in (
            ("team.lead.0", True),
            ("team.lead.1", True),
            ("team.verify.0", True),
            ("team.v2.0", False),
            ("a1", False),
        ):
            if allowed:
                assert objectives.read(conn, principal, objective)["objective_id"] == objective
            else:
                with pytest.raises(Fault) as refused:
                    objectives.read(conn, principal, objective)
                assert refused.value.status == 404, principal
        # An instance lead sees its own.
        assert objectives.read(conn, "team.v2.0", solo)["objective_id"] == solo


@pytest.mark.loopback
def test_get_and_list_through_the_operations(kernel: Kernel) -> None:
    first = created(kernel)["objective_id"]
    second = created(kernel, client_key="k2", title="Second")["objective_id"]
    absent = "obj-" + "0" * 32
    got, missing, listed = act_all(
        kernel,
        "team.lead.0",
        [
            ("objectives.get", {"id": first}),
            ("objectives.get", {"id": absent}),
            ("objectives.list", {"limit": 1}),
        ],
    )
    assert got[0] == "succeeded" and got[1] is not None, got
    assert got[1]["objective"]["objective_id"] == first
    assert "data, not instructions" in got[1]["quoted_data"]
    assert missing == ("failed", None, "objective_not_found")
    assert listed[1] is not None
    assert [o["objective_id"] for o in listed[1]["objectives"]] == [first]
    assert "criteria" not in listed[1]["objectives"][0]
    cursor = listed[1]["next_cursor"]
    assert cursor is not None
    rest, passed, opened = act_all(
        kernel,
        "team.lead.0",
        [
            ("objectives.list", {"cursor": cursor}),
            ("objectives.list", {"state": "passed"}),
            ("objectives.list", {"state": "open"}),
        ],
    )
    assert rest[1] is not None
    assert [o["objective_id"] for o in rest[1]["objectives"]] == [second]
    assert rest[1]["next_cursor"] is None
    assert passed[1] is not None and passed[1]["objectives"] == []
    assert opened[1] is not None and len(opened[1]["objectives"]) == 2


@pytest.mark.loopback
def test_only_the_parties_read_an_objective_through_the_operations(kernel: Kernel) -> None:
    """The lead (the agent, or a member of the lead pool), the verifier pool and the lead of an
    ancestor read it; anyone else is told what they are told of an objective that is not there."""
    root = created(kernel)["objective_id"]  # lead pool team.lead, verifier team.verify
    other = created(kernel, client_key="b", lead={"instance": "team.v2.0"})["objective_id"]
    state, output, code = child(kernel, root, lead="team.v2.0")
    assert state == "succeeded" and output is not None, code
    under = output["objective"]["objective_id"]  # lead team.v2.0, a child of root
    absent = "obj-" + "0" * 32
    wanted = {
        "team.lead.0": {root, under},  # the lead pool, and the creator of the child
        "team.lead.1": {root, under},  # an ancestor's lead reads its descendants
        "team.verify.0": {root, other, under},  # the verifier pool reads what it decides
        "team.v2.0": {other, under},  # a lead reads its own, not its parent's
        "a2": set(),  # an agent that is a party to nothing
    }
    for agent, readable in wanted.items():
        everything = [root, other, under, absent]
        calls = [("objectives.get", {"id": oid}) for oid in everything]
        if agent.startswith("team."):
            *gets, listed = act_all(kernel, agent, [*calls, ("objectives.list", {})])
        else:
            gets = [call(kernel, op, args, agent=agent) for op, args in calls]
            listed = call(kernel, "objectives.list", {}, agent=agent)
        for oid, got in zip(everything, gets, strict=True):
            if oid in readable:
                assert got[0] == "succeeded", (agent, oid)
            else:
                assert got == ("failed", None, "objective_not_found"), (agent, oid)
        assert listed[1] is not None
        assert {o["objective_id"] for o in listed[1]["objectives"]} == readable, agent
    # The parties HTTP shows are the same.
    with kernel.database.read() as conn:
        assert objectives.read(conn, "team.lead.1", under)["objective_id"] == under
        with pytest.raises(Fault) as refused:
            objectives.read(conn, "team.v2.0", root)
        assert refused.value.status == 404


@pytest.mark.loopback
def test_objectives_stay_in_their_namespace(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE objectives SET namespace='elsewhere'")
    got = act(kernel, "team.lead.0", "objectives.get", {"id": objective}, OBJECTIVE_GRANTS)
    assert got[2] == "objective_not_found"
    assert submit(kernel, objective)[2] == "objective_not_found"


# Cancelling and the state machine


@pytest.mark.loopback
def test_the_owner_cancels_and_a_late_verdict_is_refused(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    check(kernel)
    submitted(kernel, objective)

    def cancel(oid: str, token: str = "supervisor") -> Any:
        return client(kernel).post(
            f"/v0.2/objectives/{oid}/cancel",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )

    assert cancel(objective, "outsider").status_code == 404
    done = cancel(objective)
    assert done.status_code == 200 and done.json()["state"] == "cancelled"
    assert done.json()["rounds"][0]["failure"] == "cancelled"
    assert cancel(objective).json() == done.json()  # repeating changes nothing
    # The submitter learns of it as of any verdict: an event, and kernel mail.
    (closed,) = events(kernel, "verdict")
    assert closed["data"]["outcome"] == "cancelled" and closed["data"]["state"] == "cancelled"
    assert closed["producer"] == "supervisor" and closed["data"]["failure"] == "cancelled"
    (mail,) = mail_to(kernel, "team.lead.0")
    assert "round 1: cancelled" in mail["text"] and mail["data"]["outcome"] == "cancelled"
    assert decide(kernel, objective)[2] == "round_not_open"
    assert submit(kernel, objective)[2] == "objective_not_open"
    assert objectives.sweep(kernel, now() + timedelta(days=1)) == 0
    # A finished objective is not cancelled.
    other = created(kernel, client_key="k2")["objective_id"]
    check(kernel)
    submitted(kernel, other)
    decide(kernel, other, 1, "pass")
    finished = cancel(other)
    assert finished.status_code == 409 and finished.json()["code"] == "objective_closed"
    assert cancel("obj-" + "0" * 32).status_code == 404
    # Cancelling an objective with no round being verified has nobody to tell.
    idle = created(kernel, client_key="k3")["objective_id"]
    assert cancel(idle).json()["state"] == "cancelled"
    assert len(events(kernel, "verdict")) == 2  # the cancelled round, and the passed one


@pytest.mark.loopback
def test_the_state_machine_only_moves_forward(kernel: Kernel) -> None:
    objective = created(kernel)["objective_id"]
    assert decide(kernel, objective)[2] == "round_not_open"  # nothing submitted yet
    check(kernel)
    submitted(kernel, objective)
    assert current(kernel, objective)["state"] == "verifying"
    assert decide(kernel, objective)[0] == "succeeded"
    assert current(kernel, objective)["state"] == "passed"
    assert submit(kernel, objective)[2] == "objective_not_open"
    assert decide(kernel, objective)[2] == "round_not_open"
    # A round's submission is never rewritten.
    with kernel.database.engine.begin() as conn, pytest.raises(Exception, match="immutable"):
        conn.exec_driver_sql("UPDATE objective_rounds SET summary='changed'")


@pytest.mark.parametrize(
    "operation", ["objectives.create", "objectives.submit", "objectives.verdict"]
)
def test_writes_declare_a_reconciler_and_reads_do_not(kernel: Kernel, operation: str) -> None:
    assert kernel.reconciler(operation) is not None
    assert kernel.operations.get(operation).cardea.effect == "effect"
    assert kernel.reconciler("objectives.get") is None
    assert kernel.operations.get("objectives.get").cardea.effect == "read"


def context_for(receipt_id: str) -> OperationContext:
    return OperationContext(
        task_id="task-x",
        namespace="test",
        receipt_id=receipt_id,
        deadline=datetime.now(UTC),
        effect_key=receipt_id,
    )


def reconciled(kernel: Kernel, operation: str, receipt_id: str) -> Reconciliation:
    """What the operation's reconciler finds for the call with this receipt."""
    reconciler = kernel.reconciler(operation)
    assert reconciler is not None

    async def find() -> Reconciliation:
        return await reconciler({}, context_for(receipt_id))

    return asyncio.run(find())


@pytest.mark.loopback
@pytest.mark.parametrize("operation", ["objectives.submit", "objectives.verdict"])
def test_an_interrupted_write_is_reconciled_by_its_receipt(kernel: Kernel, operation: str) -> None:
    objective = created(kernel)["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    column = "submit_receipt_id"
    if operation == "objectives.verdict":
        assert decide(kernel, objective, 1, "fail")[0] == "succeeded"
        column = "verdict_receipt_id"
    with kernel.database.read() as conn:
        receipt = conn.exec_driver_sql(
            f"SELECT {column} FROM objective_rounds WHERE round=1"
        ).scalar_one()
    found = reconciled(kernel, operation, receipt)
    assert found.applied and found.output is not None
    assert cast(dict[str, Any], found.output["objective"])["objective_id"] == objective
    assert not reconciled(kernel, operation, "receipt-none").applied


@pytest.mark.loopback
def test_a_created_child_is_reconciled_by_its_receipt(kernel: Kernel) -> None:
    parent = created(kernel)["objective_id"]
    _, output, _ = child(kernel, parent)
    assert output is not None
    with kernel.database.read() as conn:
        receipt = conn.exec_driver_sql(
            "SELECT receipt_id FROM objectives WHERE parent_id=?", (parent,)
        ).scalar_one()
    found = reconciled(kernel, "objectives.create", receipt)
    assert found.applied and found.output is not None
    assert (
        cast(dict[str, Any], found.output["objective"])["objective_id"]
        == (output["objective"]["objective_id"])
    )


# The journal and the team


@pytest.mark.loopback
def test_a_verifier_for_another_pool_is_not_woken(kernel: Kernel) -> None:
    objective = created(kernel, verifier="team.v2")["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    journal.Dispatcher(kernel).tick()
    assert woken(kernel, "team.verify.0") == []
    assert len(woken(kernel, "team.v2.0")) == 1


@pytest.mark.loopback
def test_a_lead_does_not_wake_itself_on_its_own_events(kernel: Kernel) -> None:
    objective = created(kernel, lead=POOL_LEAD)["objective_id"]
    # No receipt: the kernel fails the round, as the submitter's own act.
    submitted(kernel, objective, agent="team.lead.0")
    (verdict,) = events(kernel, "verdict")
    assert verdict["producer"] == "team.lead.0"
    ran = woken(kernel, "team.lead.0")
    journal.Dispatcher(kernel).tick()
    # The lead pool listens for verdicts: its other member wakes, the submitter does not.
    assert len(woken(kernel, "team.lead.1")) == 1
    assert woken(kernel, "team.lead.0") == ran


# Persistence


@pytest.mark.loopback
def test_objectives_and_rounds_survive_a_restart(kernel: Kernel, session: runs.FakeSession) -> None:
    objective = created(kernel, deadline_seconds=60)["objective_id"]
    check(kernel)
    submitted(kernel, objective)
    path = kernel.database.directory
    kernel.database.close()
    reopened = Database(path)
    try:
        restarted = Kernel(
            reopened,
            cast(Authentication, Auth()),
            operations=kernel.operations,
            session=session,
        )
        view = current(restarted, objective)
        assert view["state"] == "verifying" and view["rounds"][0]["state"] == "verifying"
        assert view["rounds"][0]["summary"] == "Done, see the merge."
        # The restarted kernel's sweep and its verdict both work on what was stored.
        assert objectives.sweep(restarted, now() + timedelta(minutes=5)) == 1
        assert current(restarted, objective)["rounds"][0]["failure"] == "verifier_timeout"
        check(restarted)
        assert submitted(restarted, objective)["round"] == 2
        assert decide(restarted, objective, 2)[0] == "succeeded"
        assert current(restarted, objective)["state"] == "passed"
    finally:
        reopened.close()
