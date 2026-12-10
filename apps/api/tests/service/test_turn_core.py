"""A collection's turn block (ADR-046): the kernel reads every name of the turn, its events,
its reminders and its board from the collection, and a collection without one gets nothing.

The team kit's own block is exercised by the team kit's tests; here a different process (other
values, other operations, other pools) must behave per its configuration, and the kernel
modules must name none of the old process.
"""

import importlib.util
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import rfc8785
import sqlalchemy as sa
from pydantic import ValidationError
from test_records import FakeClient, run
from test_state_machines import REGISTRY, SUPERVISOR, WORK_SPEC, apply, document, kernel, stored
from test_team_kit import host, kit, team

from cardea.kernel.models import OperationState
from cardea.service import claims, records, turns, waiting
from cardea.service.database import borrow
from cardea.service.kernel import Kernel, provision
from cardea.service.models import OperationTaskRequest
from cardea.service.operation_runtime import OperationRuntime
from cardea.service.records import CollectionDocument, CollectionSpec, apply_collection
from cardea.service.turn_spec import Reminders, TurnSpec

__all__ = ["FakeClient", "kernel", "team"]  # fixtures, re-exported for this module

SERVICE = Path(__file__).resolve().parents[2] / "src" / "cardea" / "service"
EXAMPLES = Path(__file__).resolve().parents[4] / "examples" / "teams"
T0 = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)

# A process with nothing of the team kit's: other values, operations, pools and hold argument.
TICKET_TURN: dict[str, Any] = {
    "values": ["author", "checker", "boss", "observer"],
    "live_states": ["doing", "review"],
    "board_states": ["doing"],
    "hold_argument": "needs",
    "chain": {
        "required_field": "signers",
        "default_required": ["boss"],
        "approved_field": "signed",
        "start": ["ci.report"],
        "approve": {"operation": "ci.run", "match": {"/verdict": "yes"}},
        "request_changes": {"operation": "ci.run", "match": {"/verdict": "no"}},
        "on_changes": "author",
        "on_complete": "observer",
        "restart": {"to": "review", "cites": ["vcs.open_change"]},
    },
    "reminders": {"pools": {"checker": "qa"}, "every_seconds": 600, "max": 2},
}
VERBS = ("create", "read", "update", "triage", "start", "submit", "rework", "approve")


def ticket_spec(turn: dict[str, Any] | None = TICKET_TURN) -> dict[str, Any]:
    spec: dict[str, Any] = {**WORK_SPEC}
    if turn is not None:
        spec["turn"] = turn
    return spec


def collections(kernel: Kernel, **specs: dict[str, Any]) -> None:
    """Apply collections named `ticket` and `plain`, and grant the supervisor their verbs."""
    grants = tuple(f"record:{name}/{verb}" for name in specs for verb in VERBS)
    provision(kernel.database, document((*SUPERVISOR, *grants)), REGISTRY)
    for name, spec in specs.items():
        assert apply(kernel, name, spec).status_code == 200


def member(kernel: Kernel, agent: str, pool: str) -> None:
    """Make `agent` a member of `pool` (raw rows stand in for an applied group). A member
    runs only as an agent run, so the tests move its turns with `verdict`, not `settle`."""
    with closing(sqlite3.connect(kernel.database.path)) as raw, raw:
        raw.execute(
            "INSERT OR IGNORE INTO agent_groups(namespace,name,supervisor_id,generation,"
            "observed_generation,spec_json,spec_sha256,created_at,updated_at) "
            "VALUES ('test','crew','supervisor',1,1,'{}','x','2026-12-08','2026-12-08')"
        )
        raw.execute(
            "INSERT INTO group_members(principal_id,namespace,group_name,pool,ordinal,state,"
            "created_at) VALUES (?,'test','crew',?,0,'active','2026-12-08')",
            (agent, pool),
        )


def step(
    kernel: Kernel,
    collection: str,
    record_id: str,
    transition: str,
    agent: str = "a1",
    **extra: Any,
) -> tuple[str, str | None]:
    """One `records.transition`; returns (task state, failure code)."""
    grants = tuple(f"record:{collection}/{verb}" for verb in VERBS)
    state, _, code = run(
        kernel,
        "records.transition",
        {"collection": collection, "record_id": record_id, "transition": transition, **extra},
        agent=agent,
        grants=(*grants, "vcs.open_change"),
    )
    return state, code


def new_item(kernel: Kernel, collection: str, **data: Any) -> str:
    grants = tuple(f"record:{collection}/{verb}" for verb in VERBS)
    state, output, code = run(
        kernel,
        "records.create",
        {"collection": collection, "client_key": f"k{time.monotonic_ns()}", "data": data},
        grants=grants,
    )
    assert state == "succeeded" and output is not None, code
    return str(output["record"]["record_id"])


def settle(kernel: Kernel, operation: str, agent: str = "a1", **arguments: Any) -> str:
    """Run one operation to its receipt, as an operation task; returns the receipt ID."""
    request = OperationTaskRequest.model_validate(
        {
            "request_id": f"turn-{time.monotonic_ns()}",
            "agent_id": agent,
            "namespace": "test",
            "objective": f"Run {operation}",
            "operation": operation,
            "arguments": arguments,
            "grants": ["objects.read", "objects.write", operation],
        }
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    assert OperationRuntime(kernel).execute(task_id) == "succeeded"
    with kernel.database.read() as conn, borrow(conn) as tx:
        receipt = tx.get_operation(task_id, "execute")
    assert receipt.state is OperationState.SUCCEEDED
    return receipt.receipt_id


def verdict(kernel: Kernel, agent: str, record_id: str, answer: str) -> None:
    """The settled `ci.run` of a group member, as the operation runtime hands it to the turn."""
    arguments = {"record_id": record_id, "verdict": answer}
    with kernel.database.engine.begin() as conn:
        records.move_turn(conn, "test", "ci.run", arguments, agent, T0)


def turn_of(kernel: Kernel, record_id: str) -> dict[str, Any]:
    data = json.loads(stored(kernel, record_id)["data_json"])
    return {k: v for k, v in data.items() if k in ("waiting_on", "signed", "reviewed_by")}


def doing(kernel: Kernel, collection: str, **data: Any) -> str:
    """An item claimed by `a1` and in `doing`."""
    record_id = new_item(kernel, collection, title="t", **data)
    assert step(kernel, collection, record_id, "triage", args={"priority": 1})[0] == "succeeded"
    assert step(kernel, collection, record_id, "start")[0] == "succeeded"
    return record_id


# The model


PLAIN_SPEC: dict[str, Any] = {
    "supervisor": "sup",
    "schema": {"type": "object", "properties": {"title": {"type": "string"}}},
    "states": ["open", "done"],
    "initial": "open",
    "terminal": ["done"],
}


def plain_document(**spec: Any) -> CollectionDocument:
    return CollectionDocument.model_validate(
        {"metadata": {"name": "c", "namespace": "n"}, "spec": {**PLAIN_SPEC, **spec}}
    )


def test_a_spec_without_a_turn_block_keeps_its_serialization_and_digest() -> None:
    """Collections applied before ADR-046 keep their stored digest, so a re-apply is
    "unchanged" and no generation is spent."""
    stored_before: dict[str, Any] = {
        "supervisor": "sup",
        "schema": {"type": "object", "properties": {"title": {"type": "string"}}},
        "max_record_bytes": 16384,
        "guards": {"create": None, "update": None},
        "states": ["open", "done"],
        "initial": "open",
        "terminal": ["done"],
    }
    found = plain_document().spec_json()
    assert found == stored_before
    assert "turn" not in found
    digest = sha256(rfc8785.dumps(stored_before)).hexdigest()
    # The digest the release before this change computed for the same document.
    assert digest == "657f9be826fe9bf41e0459515517b39f72110b9a14ce9c7edfb79746520e85a9"
    assert plain_document().digest == digest


def test_a_turn_block_is_stored_whole_and_changes_the_digest() -> None:
    plain = plain_document()
    turned = plain_document(
        turn={"values": ["a", "b"], "live_states": ["open"], "hold_argument": None}
    )
    stored_turn = turned.spec_json()["turn"]
    assert isinstance(stored_turn, dict)
    # Defaults are written out and `hold_argument: null` (no hold) survives a round trip.
    assert stored_turn["hold_argument"] is None and stored_turn["board_states"] == []
    assert records.CollectionSpec.model_validate(turned.spec_json()).turn == turned.spec.turn
    assert turned.digest != plain.digest


def good(**changes: Any) -> dict[str, Any]:
    return {**TICKET_TURN, **changes}


@pytest.mark.parametrize(
    ("turn", "problem"),
    [
        (good(live_states=["nowhere"]), "unknown states: nowhere"),
        (good(board_states=["doing", "limbo"]), "unknown states: limbo"),
        (good(live_states=["doing", "done"]), "may not be terminal: done"),
        (
            good(chain={**TICKET_TURN["chain"], "restart": {"to": "gone", "cites": ["x.y"]}}),
            "unknown states: gone",
        ),
        (
            good(chain={**TICKET_TURN["chain"], "on_changes": "stranger"}),
            "outside turn.values: stranger",
        ),
        (
            good(reminders={"pools": {"stranger": "qa"}}),
            "outside turn.values: stranger",
        ),
        (good(owner={"value": "boss", "hand_to": "nobody"}), "outside turn.values: nobody"),
        (good(reminders={"pools": {"checker": "Not A Pool"}}), "String should match pattern"),
        (
            good(chain={**TICKET_TURN["chain"], "approvers": ["checker", "stranger"]}),
            "outside turn.values: stranger",
        ),
        (
            good(chain={**TICKET_TURN["chain"], "approvers": ["checker"]}),
            "default_required names values that may not approve: boss",
        ),
        (good(values=["author", "author"]), "repeats a value"),
        (good(values=["Upper Case"]), "String should match pattern"),
        (
            good(chain={**TICKET_TURN["chain"], "approve": {"operation": "ci.run", "extra": 1}}),
            "Extra inputs are not permitted",
        ),
    ],
)
def test_apply_refuses_a_turn_block_that_does_not_fit_its_collection(
    turn: dict[str, Any], problem: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(problem)):
        CollectionDocument.model_validate(
            {"metadata": {"name": "t", "namespace": "test"}, "spec": ticket_spec(turn)}
        )


def test_apply_refuses_a_turn_block_on_a_collection_without_states() -> None:
    plain = {k: v for k, v in PLAIN_SPEC.items() if k not in ("states", "initial", "terminal")}
    with pytest.raises(ValidationError, match="turn needs a collection with states"):
        CollectionDocument.model_validate(
            {
                "metadata": {"name": "t", "namespace": "n"},
                "spec": {**plain, "turn": {"values": ["a"], "live_states": ["open"]}},
            }
        )


def test_a_closed_schema_must_declare_the_fields_the_block_writes() -> None:
    closed = {
        "type": "object",
        "properties": {"title": {"type": "string"}, "signers": {}},
        "additionalProperties": False,
    }
    with pytest.raises(ValidationError, match="outside the schema: signed"):
        CollectionDocument.model_validate(
            {
                "metadata": {"name": "t", "namespace": "test"},
                "spec": {**ticket_spec(), "schema": closed},
            }
        )


def test_a_chain_may_limit_which_values_approve() -> None:
    """Without `approvers` every value may approve; with it, only those (and the others an item
    lists, or a member's pool names, are ignored)."""
    everyone = TurnSpec.model_validate(TICKET_TURN)
    assert everyone.approver_values() == everyone.values
    assert waiting.required(everyone, {"signers": ["observer", "author"]}) == ["author", "observer"]
    assert waiting.approver_of(everyone, "crew.author") == "author"
    chain = {**TICKET_TURN["chain"], "approvers": ["checker", "boss"]}
    limited = TurnSpec.model_validate({**TICKET_TURN, "chain": chain})
    assert limited.approver_values() == ("checker", "boss")
    assert waiting.required(limited, {"signers": ["observer", "boss", "author"]}) == ["boss"]
    assert waiting.required(limited, {"signers": ["observer"]}) == ["boss"]
    assert waiting.approver_of(limited, "crew.author") is None
    assert waiting.approver_of(limited, "crew.boss") == "boss"


def test_the_service_refuses_a_bad_block_when_applying(kernel: Kernel) -> None:
    refused = apply(kernel, "work", ticket_spec(good(live_states=["done"])))
    assert refused.status_code == 422, refused.json()
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM collections").scalar_one() == 0


# Behaviour per configuration


def test_a_collection_with_another_process_moves_the_turn_per_its_configuration(
    kernel: Kernel,
) -> None:
    collections(kernel, ticket=ticket_spec())
    member(kernel, "crew.checker.0", "checker")
    member(kernel, "crew.boss.0", "boss")
    member(kernel, "crew.guest.0", "guest")
    rid = doing(kernel, "ticket", signers=["boss", "checker", "stranger"])

    # The configured start operation puts the turn on the first required value, in the order
    # of `values` (checker before boss), and a value outside `values` is not required.
    settle(kernel, "ci.report", record_id=rid)
    assert turn_of(kernel, rid) == {"waiting_on": "checker", "signed": []}
    since = json.loads(stored(kernel, rid)["data_json"])["waiting_since"]

    # Other arguments of the approve operation move nothing; the matching ones do.
    verdict(kernel, "crew.checker.0", rid, "maybe")
    assert turn_of(kernel, rid) == {"waiting_on": "checker", "signed": []}
    verdict(kernel, "crew.checker.0", rid, "yes")
    assert turn_of(kernel, rid) == {"waiting_on": "boss", "signed": ["checker"]}
    # The turn changed, so its clock restarted; it does not move while the turn stays.
    assert json.loads(stored(kernel, rid)["data_json"])["waiting_since"] == T0.isoformat() != since

    # An approval by a member that is not required (the checker again, or a pool the block
    # does not know) adds nothing.
    verdict(kernel, "crew.checker.0", rid, "yes")
    verdict(kernel, "crew.guest.0", rid, "yes")
    assert turn_of(kernel, rid) == {"waiting_on": "boss", "signed": ["checker"]}

    # A change request returns the turn to the configured value and drops the requester's
    # approval only.
    verdict(kernel, "crew.boss.0", rid, "no")
    assert turn_of(kernel, rid) == {"waiting_on": "author", "signed": ["checker"]}

    # Starting again clears the approvals; the last approval hands the turn on.
    settle(kernel, "ci.report", record_id=rid)
    assert turn_of(kernel, rid) == {"waiting_on": "checker", "signed": []}
    verdict(kernel, "crew.checker.0", rid, "yes")
    verdict(kernel, "crew.boss.0", rid, "yes")
    assert turn_of(kernel, rid) == {"waiting_on": "observer", "signed": ["checker", "boss"]}


def test_an_operation_the_chain_does_not_list_moves_nothing(kernel: Kernel) -> None:
    """The old process's operations mean nothing to a collection that does not list them."""
    collections(kernel, ticket=ticket_spec())
    rid = doing(kernel, "ticket")
    settle(kernel, "vcs.open_change", record_id=rid, title="t")
    assert turn_of(kernel, rid) == {}


def test_only_records_in_live_states_and_of_a_chained_collection_move(kernel: Kernel) -> None:
    collections(kernel, ticket=ticket_spec())
    waiting_item = new_item(kernel, "ticket", title="t")
    assert step(kernel, "ticket", waiting_item, "triage", args={"priority": 1})[0] == "succeeded"
    settle(kernel, "ci.report", record_id=waiting_item)  # `ready` is not a live state
    assert turn_of(kernel, waiting_item) == {}
    settle(kernel, "ci.report", record_id="rec-unknown")  # no such record: nothing, no error


def test_a_hold_uses_the_configured_argument_and_validates_it(kernel: Kernel) -> None:
    collections(kernel, ticket=ticket_spec())
    # `waiting_on` is not this block's hold argument, so it is just data in the arguments.
    other = new_item(kernel, "ticket", title="o")
    ignored = step(kernel, "ticket", other, "triage", args={"priority": 1, "waiting_on": "boss"})
    assert ignored[0] == "succeeded"
    assert turn_of(kernel, other) == {}
    held = new_item(kernel, "ticket", title="h")
    assert step(kernel, "ticket", held, "triage", args={"priority": 1, "needs": "boss"})[0] == (
        "succeeded"
    )
    assert turn_of(kernel, held) == {"waiting_on": "boss"}
    wrong = new_item(kernel, "ticket", title="v")
    refused = step(kernel, "ticket", wrong, "triage", args={"priority": 1, "needs": "tl"})
    assert refused[0] != "succeeded" and refused[1] == "waiting_on_invalid"
    assert stored(kernel, wrong)["state"] == "open"


def test_a_cited_receipt_into_the_restart_state_starts_the_chain_over(kernel: Kernel) -> None:
    collections(kernel, ticket=ticket_spec())
    member(kernel, "crew.checker.0", "checker")
    rid = doing(kernel, "ticket", signers=["checker"])
    settle(kernel, "ci.report", record_id=rid)
    verdict(kernel, "crew.checker.0", rid, "yes")
    assert turn_of(kernel, rid) == {"waiting_on": "observer", "signed": ["checker"]}
    change = settle(kernel, "vcs.open_change", record_id=rid, title="t")
    state, code = step(kernel, "ticket", rid, "submit", claim_epoch=1, receipt_id=change)
    assert (state, code) == ("succeeded", None)
    assert stored(kernel, rid)["state"] == "review"
    assert turn_of(kernel, rid) == {"waiting_on": "checker", "signed": []}


def test_a_finished_item_waits_on_no_one(kernel: Kernel) -> None:
    collections(kernel, ticket=ticket_spec())
    rid = doing(kernel, "ticket", signers=["checker"])
    change = settle(kernel, "vcs.open_change", record_id=rid, title="t")
    assert step(kernel, "ticket", rid, "submit", claim_epoch=1, receipt_id=change)[0] == "succeeded"
    settle(kernel, "ci.report", record_id=rid)
    assert turn_of(kernel, rid)["waiting_on"] == "checker"
    assert step(kernel, "ticket", rid, "approve", "a2")[0] == "succeeded"
    assert stored(kernel, rid)["state"] == "done"
    assert turn_of(kernel, rid) == {}
    data = json.loads(stored(kernel, rid)["data_json"])
    assert "waiting_since" not in data


def test_a_collection_without_a_turn_block_gets_no_turn_fields(kernel: Kernel) -> None:
    """Nothing the old process did happens: not on events, not on holds, not on finishing."""
    collections(kernel, plain=ticket_spec(None))
    rid = doing(kernel, "plain")
    settle(kernel, "ci.report", record_id=rid)
    verdict(kernel, "crew.checker.0", rid, "yes")
    settle(kernel, "vcs.open_change", record_id=rid, title="t")
    assert turn_of(kernel, rid) == {}
    other = new_item(kernel, "plain", title="o")
    assert (
        step(kernel, "plain", other, "triage", args={"priority": 1, "waiting_on": "tl"})[0]
        == "succeeded"
    )
    assert turn_of(kernel, other) == {}
    with kernel.database.read() as conn:
        assert records.turn_of(conn, "test", "plain") is None
        assert records.turns_of(conn, "test") == {}


def test_turns_of_lists_only_live_collections_with_a_block(kernel: Kernel) -> None:
    collections(kernel, ticket=ticket_spec(), plain=ticket_spec(None))
    with kernel.database.read() as conn:
        found = records.turns_of(conn, "test")
        assert list(found) == ["ticket"] and found["ticket"].values[0] == "author"
        assert records.turn_of(conn, "test", "ticket") == found["ticket"]
        assert records.turn_of(conn, "test", "missing") is None
        assert records.turns_of(conn, "elsewhere") == {}


# Reminders


def planted(
    kernel: Kernel, collection: str, record_id: str, state: str, data: dict[str, Any]
) -> None:
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO records(namespace,collection,record_id,data_json,state,claim_epoch,"
            "version,created_by,created_at,updated_at) "
            "VALUES ('dev',?,?,?,?,0,1,'sup-dev','2026-12-08','2026-12-08')",
            (collection, record_id, json.dumps(data), state),
        )


def test_reminders_come_from_each_collections_own_pools_and_cadence(
    team: tuple[Kernel, Any],
) -> None:
    kernel, _ = team
    review = {
        "supervisor": "sup-dev",
        "schema": {"type": "object", "properties": {"title": {"type": "string"}}},
        "states": ["new", "active", "done"],
        "initial": "new",
        "terminal": ["done"],
        "turn": {
            "values": ["author", "checker"],
            "live_states": ["active"],
            "board_states": ["active"],
            "reminders": {"pools": {"checker": "pe"}, "every_seconds": 600, "max": 2},
        },
    }
    plain = {k: v for k, v in review.items() if k != "turn"}
    quiet = {**review, "turn": {**cast(dict[str, Any], review["turn"]), "reminders": None}}
    with kernel.database.engine.begin() as conn:
        for name, spec in (("review", review), ("plain", plain), ("quiet", quiet)):
            document_ = CollectionDocument.model_validate(
                {"metadata": {"name": name, "namespace": "dev"}, "spec": spec}
            )
            apply_collection(conn, "sup-dev", document_, dry_run=False)
    since = T0.isoformat()
    waited = {"waiting_on": "checker", "waiting_since": since}
    planted(kernel, "review", "rev-1", "active", {"title": "a", **waited})
    planted(kernel, "review", "rev-2", "active", {"title": "b", "waiting_on": "author"})
    planted(kernel, "review", "rev-3", "new", {"title": "c", **waited})  # not a board state
    planted(kernel, "plain", "pln-1", "active", {"title": "d", **waited})  # no turn block
    planted(kernel, "quiet", "qui-1", "active", {"title": "e", **waited})  # no reminders

    assert turns.reminders(kernel, T0 + timedelta(minutes=9)) == []
    (first,) = turns.reminders(kernel, T0 + timedelta(minutes=11))
    assert turns.reminders(kernel, T0 + timedelta(minutes=12)) == []
    with kernel.database.read() as conn:
        agent, request_id = conn.exec_driver_sql(
            "SELECT agent_id,request_id FROM task_bindings WHERE task_id=?", (first,)
        ).one()
        bound = json.loads(
            conn.exec_driver_sql(
                "SELECT payload FROM events WHERE event_type='task.bound' AND task_id=?", (first,)
            ).scalar_one()
        )
    # The pool named by the block (not the value's own name) is woken, the request ID names the
    # record and the interval, and the context names the collection.
    assert agent == "dev-team.pe.0"
    assert request_id == turns.reminder_request_id(agent, "rev-1", since, 1)
    context = (bound["turn"], bound["waiting_on"], bound["reminder"])
    assert context == ("review/rev-1", "checker", "1")
    config = Reminders(pools={"checker": "pe"}, every_seconds=600, max=2)
    assert [turns.interval(T0, T0 + timedelta(minutes=m), config) for m in (5, 10, 25, 600)] == [
        0,
        1,
        2,
        2,
    ]


# The kernel names nothing of the old process


BANNED = re.compile(
    r"""["'](?:work|tl|pe|ux|dev|merger|owner|decisions)["']|\bmock\b|\bvcs\.""", re.IGNORECASE
)


@pytest.mark.parametrize(
    "module",
    [
        "waiting.py",
        "turns.py",
        "operation_runtime.py",
        "group_overview.py",
        "turn_spec.py",
        "records.py",
    ],
)
def test_kernel_turn_code_names_no_role_collection_or_operation(module: str) -> None:
    """ADR-046 acceptance 6: the team's roles, its collections and its `vcs.*` operations live
    in the team kit and the migration, never in the modules that move, remind and show turns."""
    source = (SERVICE / module).read_text()
    found = [
        (number, line.strip())
        for number, line in enumerate(source.splitlines(), 1)
        if BANNED.search(line)
    ]
    assert found == [], f"{module} names the old process: {found}"


# The migration


def migration() -> Any:
    path = SERVICE / "migrations" / "versions" / "m36_turn_spec.py"
    spec = importlib.util.spec_from_file_location("m36_turn_spec", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_migration(conn: sa.Connection) -> None:
    module = migration()
    module.op = SimpleNamespace(get_bind=lambda: conn)
    module.upgrade()


def collection_row(conn: sa.Connection, namespace: str, name: str) -> tuple[dict[str, Any], str]:
    text, digest = conn.exec_driver_sql(
        "SELECT spec_json,spec_digest FROM collections WHERE namespace=? AND name=?",
        (namespace, name),
    ).one()
    return json.loads(text), str(digest)


def without_turn(conn: sa.Connection, namespace: str, name: str) -> None:
    """Put a collection back as an earlier release stored it: no `turn`, its digest from that."""
    spec, _ = collection_row(conn, namespace, name)
    spec.pop("turn")
    conn.exec_driver_sql(
        "UPDATE collections SET spec_json=?,spec_digest=? WHERE namespace=? AND name=?",
        (json.dumps(spec), sha256(rfc8785.dumps(spec)).hexdigest(), namespace, name),
    )


def test_the_migration_gives_a_work_collection_of_an_earlier_release_its_turn_block(
    team: tuple[Kernel, Any],
) -> None:
    kernel, _ = team
    module = kit()
    current = module.work_collection(host())
    with kernel.database.engine.begin() as conn:
        expected = collection_row(conn, "dev", "work")
        assert expected[0]["turn"] == TurnSpec.model_validate(current["spec"]["turn"]).model_dump(
            mode="json"
        )
        without_turn(conn, "dev", "work")
        before = collection_row(conn, "dev", "work")
        assert "turn" not in before[0] and before[1] != expected[1]
        # Another namespace's collections that look alike, but are not the team's: left alone.
        for namespace, name, states in (
            ("other", "work", ["open", "in_progress"]),
            ("other", "plain", ["open", "in_progress", "in_review"]),
        ):
            spec = {**before[0], "states": states}
            conn.exec_driver_sql(
                "INSERT INTO collections(namespace,name,supervisor_id,generation,spec_json,"
                "spec_digest,created_at,updated_at) VALUES (?,?,'sup-dev',1,?,'d','t','t')",
                (namespace, name, json.dumps(spec)),
            )
        conn.exec_driver_sql(
            "INSERT INTO collections(namespace,name,supervisor_id,generation,spec_json,"
            "spec_digest,created_at,updated_at) VALUES ('third','work','sup-dev',1,?,'d','t','t')",
            (json.dumps({**before[0], "turn": {"values": ["a"], "live_states": ["open"]}}),),
        )

        run_migration(conn)

        # Exactly what applying the team kit's collection stores, digest included.
        assert collection_row(conn, "dev", "work") == expected
        assert collection_row(conn, "other", "work")[1] == "d"
        assert "turn" not in collection_row(conn, "other", "work")[0]
        assert "turn" not in collection_row(conn, "other", "plain")[0]
        assert collection_row(conn, "third", "work")[0]["turn"]["values"] == ["a"]
        # Running it again changes nothing.
        run_migration(conn)
        assert collection_row(conn, "dev", "work") == expected
        generation = conn.exec_driver_sql(
            "SELECT generation FROM collections WHERE namespace='dev' AND name='work'"
        ).scalar_one()
        # A re-apply of the kit's document is a no-op: same digest, same generation.
        again = apply_collection(
            conn, "sup-dev", CollectionDocument.model_validate(current), dry_run=False
        )
        assert again["plan"]["change"] == "unchanged"
        assert again["metadata"]["generation"] == generation
        turn = records.turn_of(conn, "dev", "work")
    assert turn == TurnSpec.model_validate(module.work_turn())


def test_the_migration_has_a_head_and_cannot_be_downgraded() -> None:
    module = migration()
    assert (module.revision, module.down_revision) == ("m36_turn_spec", "m35_objectives")
    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        module.downgrade()


# Fitting the block to the collection it migrates, and loading what does not fit


def example_work(name: str) -> dict[str, Any]:
    document = json.loads((EXAMPLES / name / "collection.work.json").read_text())
    return cast(dict[str, Any], document["spec"])


def earlier(spec: dict[str, Any]) -> dict[str, Any]:
    """A spec as an earlier release stored it (no `turn`)."""
    return CollectionDocument.model_validate(
        {"metadata": {"name": "work", "namespace": "n"}, "spec": spec}
    ).spec_json()


def plant_collection(
    conn: sa.Connection, namespace: str, spec: dict[str, Any], *, deleted: bool = False
) -> None:
    conn.exec_driver_sql(
        "INSERT INTO collections(namespace,name,supervisor_id,generation,spec_json,spec_digest,"
        "created_at,updated_at,deleted_at) VALUES (?,'work','supervisor',1,?,?,'t','t',?)",
        (
            namespace,
            json.dumps(spec),
            sha256(rfc8785.dumps(spec)).hexdigest(),
            "t" if deleted else None,
        ),
    )


def plant_lapsed_claim(conn: sa.Connection, namespace: str) -> None:
    conn.exec_driver_sql(
        "INSERT INTO records(namespace,collection,record_id,data_json,state,holder,claim_epoch,"
        "lease_expires_at,version,created_by,created_at,updated_at) VALUES "
        "(?,'work','lapsed-1','{\"title\":\"t\"}','in_progress','a1',1,"
        "'2026-01-01T00:00:00+00:00',1,'a1','t','t')",
        (namespace,),
    )


def claim_holder(kernel: Kernel, namespace: str) -> object:
    with kernel.database.read() as conn:
        return conn.exec_driver_sql(
            "SELECT holder FROM records WHERE namespace=? AND record_id='lapsed-1'", (namespace,)
        ).scalar_one()


def variant(base: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {**base, **changes}


FIELDS: dict[str, Any] = dict.fromkeys(
    ("required_reviewers", "reviewed_by", "mock_version", "mock_url"), {}
)
SOFTWARE = example_work("software-team")
WITH_APPROVED = variant(
    SOFTWARE, states=[*SOFTWARE["states"][:-2], "approved", "done", "cancelled"]
)
CLOSED = {**SOFTWARE["schema"], "additionalProperties": False}
CLOSED_WITH_FIELDS = {**CLOSED, "properties": {**CLOSED["properties"], **FIELDS}}
NO_TABLE = {k: v for k, v in SOFTWARE.items() if k not in ("transitions", "claims")}
OPEN_TWO = ["in_progress", "in_review"]
OPEN_THREE = [*OPEN_TWO, "approved"]


@pytest.mark.parametrize(
    ("spec", "live"),
    [
        (SOFTWARE, OPEN_TWO),
        (example_work("dev-team"), OPEN_TWO),
        (WITH_APPROVED, OPEN_THREE),
        (variant(WITH_APPROVED, terminal=["approved", "done", "cancelled"]), OPEN_TWO),
        (
            variant(WITH_APPROVED, schema=CLOSED_WITH_FIELDS),
            OPEN_THREE,
        ),
        # Cannot hold the block: left exactly as stored.
        (variant(SOFTWARE, schema=CLOSED), None),
        (variant(NO_TABLE, terminal=["in_review", "done", "cancelled"]), None),
        (variant(NO_TABLE, states=["open", "in_progress", "done"], terminal=["done"]), None),
    ],
    ids=[
        "software-team",
        "dev-team",
        "approved-live",
        "approved-terminal",
        "closed-schema-with-fields",
        "closed-schema-without-fields",
        "review-terminal",
        "no-review-state",
    ],
)
def test_the_migration_fits_the_block_to_the_collection_or_leaves_it(
    kernel: Kernel, logs: pytest.LogCaptureFixture, spec: dict[str, Any], live: list[str] | None
) -> None:
    """Every spec the migration writes still loads, with the behaviour the old code had in the
    states the collection has, and the sweeps over all collections keep running."""
    before = earlier(spec)
    with kernel.database.engine.begin() as conn:
        plant_collection(conn, "n", before)
        plant_lapsed_claim(conn, "n")
        run_migration(conn)
        text, digest = collection_row(conn, "n", "work")
    if live is None:
        assert (text, digest) == (before, sha256(rfc8785.dumps(before)).hexdigest())
    else:
        assert text["turn"]["live_states"] == live and text["turn"]["board_states"] == OPEN_TWO
        assert digest == sha256(rfc8785.dumps(text)).hexdigest()
        # Loads strictly: no fallback is needed for what the migration wrote.
        assert CollectionSpec.model_validate_json(json.dumps(text)).turn is not None
        with kernel.database.read() as conn:
            assert list(records.turns_of(conn, "n")) == ["work"]
    claims.upkeep(kernel, T0 + timedelta(days=400))
    assert [r for r in logs.records if "upkeep failed" in r.getMessage()] == []
    assert claim_holder(kernel, "n") is None


def test_the_migration_leaves_a_deleted_collection_alone(kernel: Kernel) -> None:
    before = earlier(SOFTWARE)
    with kernel.database.engine.begin() as conn:
        plant_collection(conn, "gone", before, deleted=True)
        run_migration(conn)
        assert collection_row(conn, "gone", "work")[0] == before


def test_a_stored_block_that_does_not_fit_is_ignored_with_one_warning(
    kernel: Kernel, logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It must not make the collection, or every sweep over all collections, unloadable.

    The warning is once per process, so the set of what was reported starts empty here; and the
    records come through `logs`, which survives an earlier test in the worker having replaced
    the `cardea` logger's handler (`session_worker.quiet_logging`, `configure_logging`)."""
    monkeypatch.setattr(records, "_IGNORED", set())
    collections(kernel, ticket=ticket_spec())
    broken = earlier(SOFTWARE)
    broken["turn"] = {**TurnSpec.model_validate(TICKET_TURN).model_dump(mode="json")}
    broken["turn"]["live_states"] = ["nowhere"]
    with kernel.database.engine.begin() as conn:
        plant_collection(conn, "test", broken)
        plant_lapsed_claim(conn, "test")
    text = json.dumps(broken)
    with pytest.raises(ValidationError):
        CollectionSpec.model_validate_json(text)
    assert records.load_spec(text).turn is None
    assert records.load_spec(text).states == tuple(SOFTWARE["states"])
    assert len([r for r in logs.records if "turn block ignored" in r.getMessage()]) == 1
    with kernel.database.read() as conn:
        assert list(records.turns_of(conn, "test")) == ["ticket"]
        assert list(records.turns_moved_by(conn, "test", "ci.report")) == ["ticket"]
    # The others keep their turn, and the sweeps run.
    rid = doing(kernel, "ticket")
    settle(kernel, "ci.report", record_id=rid)
    assert turn_of(kernel, rid)["waiting_on"] == "boss"
    claims.upkeep(kernel, T0 + timedelta(days=400))
    assert [r for r in logs.records if "upkeep failed" in r.getMessage()] == []
    assert claim_holder(kernel, "test") is None
    # A spec that is bad for another reason is still refused.
    worse = {**broken, "initial": "missing"}
    with pytest.raises(ValidationError):
        records.load_spec(json.dumps(worse))


def test_settlement_parses_only_the_collections_whose_chain_lists_the_operation(
    kernel: Kernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    collections(kernel, ticket=ticket_spec(), plain=ticket_spec(None))
    seen: list[str] = []
    original = records.load_spec

    def counting(text: str) -> CollectionSpec:
        seen.append(text)
        return original(text)

    monkeypatch.setattr(records, "load_spec", counting)
    with kernel.database.read() as conn:
        assert records.turns_moved_by(conn, "test", "vcs.merge") == {}
        assert seen == []
        assert list(records.turns_moved_by(conn, "test", "ci.run")) == ["ticket"]
        assert list(records.turns_moved_by(conn, "test", "ci.report")) == ["ticket"]
    assert len(seen) == 2
