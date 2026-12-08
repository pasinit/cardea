"""`waiting_on`: whose turn it is on a work item, set by events, read by the work board.

Run against the team kit's turn block (ADR-046), which reproduces the process the kernel
held before: the same events move the turn the same way.
"""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa

from cardea.service import team_status, waiting
from cardea.service.database import Fault
from cardea.service.turn_spec import TurnSpec

T0 = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)


def work_turn() -> TurnSpec:
    path = Path(__file__).resolve().parents[4] / "deploy" / "team-kit" / "teamkit.py"
    spec = importlib.util.spec_from_file_location("teamkit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return TurnSpec.model_validate(module.work_turn())


WORK = work_turn()


def test_the_enum_is_validated_and_unknown_values_refused() -> None:
    for value in WORK.values:
        assert waiting.validate(WORK, value) == value
    for bad in ("boss", "", None, 3, ["dev"]):
        with pytest.raises(Fault) as refused:
            waiting.validate(WORK, bad)
        assert refused.value.code == "waiting_on_invalid"


def test_since_resets_only_when_the_turn_changes() -> None:
    first = waiting.apply(WORK, {"title": "t"}, "ux", T0)
    assert first["waiting_since"] == T0.isoformat()
    same = waiting.apply(WORK, first, "ux", T1)
    assert same["waiting_since"] == T0.isoformat()
    other = waiting.apply(WORK, same, "pe", T1)
    assert (other["waiting_on"], other["waiting_since"]) == ("pe", T1.isoformat())


def test_clearing_removes_both_fields() -> None:
    data = waiting.apply(WORK, {"title": "t"}, "dev", T0, ["ux"])
    assert waiting.apply(WORK, data, None, T1) == {"title": "t"}


def test_a_push_waits_on_the_required_reviewers_else_the_team_lead() -> None:
    assert waiting.turn(WORK, {}, "vcs.open_change", {}, "dev") == ("tl", [])
    data = {"required_reviewers": ["pe", "ux"], "reviewed_by": ["ux"]}
    assert waiting.turn(WORK, data, "vcs.push_branch", {}, None) == ("ux", [])


def test_changes_requested_waits_on_the_developer() -> None:
    data = {"required_reviewers": ["ux", "pe"], "reviewed_by": ["ux", "pe"]}
    changes = {"event": "REQUEST_CHANGES"}
    assert waiting.turn(WORK, data, "vcs.review", changes, "pe") == ("dev", ["ux"])


def test_a_pass_from_every_required_reviewer_waits_on_the_merger() -> None:
    data = {"required_reviewers": ["ux", "pe"]}
    first = waiting.turn(WORK, data, "vcs.review", {"event": "APPROVE"}, "pe")
    assert first == ("ux", ["pe"])
    again = {**data, "reviewed_by": ["pe"]}
    last = waiting.turn(WORK, again, "vcs.review", {"event": "APPROVE"}, "ux")
    assert last == ("merger", ["pe", "ux"])
    assert waiting.turn(WORK, {}, "vcs.review", {"event": "APPROVE"}, "tl") == ("merger", ["tl"])


def test_a_comment_and_other_operations_move_nothing() -> None:
    assert waiting.turn(WORK, {}, "vcs.review", {"event": "COMMENT"}, "ux") is None
    assert waiting.turn(WORK, {}, "vcs.merge", {}, "dev") is None


def test_approvers_come_from_the_pool_name_when_the_chain_lets_them_approve() -> None:
    assert waiting.approver_of(WORK, "dev-team.ux") == "ux"
    assert waiting.approver_of(WORK, "dev-team.dev") is None  # a value, but not an approver
    assert waiting.approver_of(WORK, "dev-team.nobody") is None
    assert waiting.approver_of(WORK, None) is None


def test_an_item_naming_values_that_may_not_approve_has_them_dropped() -> None:
    """`dev`, `owner` and `merger` are values of the turn but not reviewers: as before, an item
    that lists them (or approvals by them) is read as if it did not."""
    data = {"required_reviewers": ["owner", "pe", "dev", "ux", "merger"]}
    assert waiting.required(WORK, data) == ["ux", "pe"]
    assert waiting.required(WORK, {"required_reviewers": ["dev", "owner"]}) == ["tl"]
    assert waiting.required(WORK, {"required_reviewers": "ux"}) == ["tl"]
    approve = {"event": "APPROVE"}
    unneeded = {**data, "reviewed_by": ["dev", "owner"]}
    assert waiting.turn(WORK, unneeded, "vcs.review", approve, "dev") == ("ux", [])
    assert waiting.turn(WORK, data, "vcs.push_branch", {}, None) == ("ux", [])
    changes = {"event": "REQUEST_CHANGES"}
    assert waiting.turn(WORK, {"reviewed_by": ["merger", "ux"]}, "vcs.review", changes, "pe") == (
        "dev",
        ["ux"],
    )


def test_a_hold_or_question_sets_the_turn_from_the_transition_arguments() -> None:
    held = waiting.hold(WORK, {"title": "t"}, {"args": {"waiting_on": "owner"}}, T0)
    assert held["waiting_on"] == "owner"
    assert waiting.hold(WORK, {"title": "t"}, {"args": {}}, T0) == {"title": "t"}
    with pytest.raises(Fault):
        waiting.hold(WORK, {}, {"args": {"waiting_on": "nobody"}}, T0)


def planted(data: dict[str, object], state: str = "in_review") -> sa.Connection:
    conn = sa.create_engine("sqlite://").connect()
    conn.exec_driver_sql(
        "CREATE TABLE records(seq INTEGER PRIMARY KEY,namespace TEXT,collection TEXT,"
        "record_id TEXT,state TEXT,data_json TEXT)"
    )
    conn.exec_driver_sql(
        "INSERT INTO records VALUES(1,'ns','work','rec-1',?,?)", (state, json.dumps(data))
    )
    return conn


def stored(conn: sa.Connection) -> dict[str, object]:
    found: dict[str, object] = json.loads(
        conn.exec_driver_sql("SELECT data_json FROM records").scalar_one()
    )
    return found


def test_an_event_naming_the_record_moves_the_turn_in_the_same_connection() -> None:
    conn = planted({"title": "t", "required_reviewers": ["ux"]})
    push = {"record_id": "rec-1"}
    waiting.record_event(conn, "ns", {"work": WORK}, "vcs.push_branch", push, "dev", T0)
    assert stored(conn)["waiting_on"] == "ux"
    review = {"record_id": "rec-1", "event": "REQUEST_CHANGES"}
    waiting.record_event(conn, "ns", {"work": WORK}, "vcs.review", review, "ux", T1)
    data = stored(conn)
    assert (data["waiting_on"], data["waiting_since"]) == ("dev", T1.isoformat())


def test_events_ignore_other_records_and_finished_items() -> None:
    conn = planted({"title": "t"}, state="done")
    turns = {"work": WORK}
    waiting.record_event(conn, "ns", turns, "vcs.push_branch", {"record_id": "rec-1"}, None, T0)
    waiting.record_event(conn, "ns", turns, "vcs.push_branch", {"record_id": "rec-2"}, None, T0)
    waiting.record_event(conn, "ns", turns, "vcs.push_branch", {}, None, T0)
    assert stored(conn) == {"title": "t"}


def item(since: str | None, state: str = "in_review") -> dict[str, object]:
    return {"state": state, "waiting_since": since}


def test_the_board_lists_the_longest_wait_first_and_missing_last() -> None:
    items = [item(None), item("2026-12-01T02:00:00+00:00"), item("2026-11-30T02:00:00+00:00")]
    assert [i["waiting_since"] for i in team_status.by_wait(items)] == [
        "2026-11-30T02:00:00+00:00",
        "2026-12-01T02:00:00+00:00",
        None,
    ]


def test_only_items_being_worked_show_the_turn_and_bad_values_read_as_missing() -> None:
    def show(state: str, on: object, since: object) -> dict[str, object]:
        return waiting.shown(WORK, state, on, since)

    assert show("in_review", "pe", "s") == {"waiting_on": "pe", "waiting_since": "s"}
    assert show("in_progress", "x", 5) == {"waiting_on": None, "waiting_since": None}
    assert show("ready", "pe", "s") == {}
    assert waiting.shown(None, "in_review", "pe", "s") == {}
