"""Tamper-evident audit export and cost per work item."""

import json
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from cardea.service import audit_export as audit

SCHEMA = (
    "CREATE TABLE events (cursor INTEGER PRIMARY KEY, event_id TEXT, namespace TEXT, "
    "event_type TEXT, producer_id TEXT, task_id TEXT, correlation_id TEXT, "
    "occurred_at TEXT, payload TEXT)",
    "CREATE TABLE record_events (event_id INTEGER PRIMARY KEY, namespace TEXT, collection TEXT, "
    "record_id TEXT, version INTEGER, kind TEXT, actor TEXT, task_id TEXT, receipt_id TEXT, "
    "old_json TEXT, new_json TEXT, at TEXT)",
    "CREATE TABLE run_attempt_costs (task_id TEXT, attempt INTEGER, cost_usd REAL, "
    "recorded_at TEXT)",
)
SECRET = "sk-ant-secret-token"


@pytest.fixture
def conn() -> Iterator[sa.Connection]:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        for statement in SCHEMA:
            c.exec_driver_sql(statement)
        for n in range(3):
            c.exec_driver_sql(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                (n + 1, f"e{n}", "ns", "op", "kernel", f"t{n}", f"c{n}", "2026-01-01", SECRET),
            )
        for n, (record, task) in enumerate([("a", "t0"), ("b", "t1"), ("a", "t1"), ("c", None)]):
            c.exec_driver_sql(
                "INSERT INTO record_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (n + 1, "ns", "work", record, 1, "updated", "dev", task, None, None, SECRET, "x"),
            )
        for task, attempt, cost in [("t0", 1, 1.5), ("t1", 1, 0.25), ("t1", 2, 0.25), ("t9", 1, 2)]:
            c.exec_driver_sql(
                "INSERT INTO run_attempt_costs VALUES (?,?,?,?)", (task, attempt, cost, "x")
            )
        yield c


def test_export_verifies_and_leaks_nothing(conn: sa.Connection) -> None:
    lines = audit.export(conn, key=b"k")
    assert SECRET not in "\n".join(lines)
    verdict = audit.verify(lines, key=b"k")
    assert verdict.ok and verdict.entries == 8
    assert audit.verify(lines, head=verdict.head).ok


def test_cost_per_item_sums_to_total(conn: sa.Connection) -> None:
    result = audit.costs(conn)
    assert result["items"]["a"]["cost_usd"] == 1.5
    assert result["items"]["b"]["cost_usd"] == 0.5
    assert result["items"][audit.UNATTRIBUTED]["cost_usd"] == 2
    assert result["total_usd"] == 4.0
    assert sum(i["cost_usd"] for i in result["items"].values()) == result["total_usd"]


def test_edit_fails_at_position(conn: sa.Connection) -> None:
    lines = audit.export(conn)
    row = json.loads(lines[4])
    row["actor"] = "someone-else"
    lines[4] = json.dumps(row)
    verdict = audit.verify(lines)
    assert (verdict.ok, verdict.position, verdict.reason) == (False, 4, "digest_mismatch")


def test_removed_entry_fails_at_position(conn: sa.Connection) -> None:
    lines = audit.export(conn)
    del lines[2]
    verdict = audit.verify(lines)
    assert (verdict.ok, verdict.position, verdict.reason) == (False, 2, "gap_or_reorder")


def test_cut_tail_and_signature(conn: sa.Connection) -> None:
    lines = audit.export(conn, key=b"k")
    head = audit.verify(lines).head
    cut = lines[:3] + [lines[-1]]
    assert audit.verify(cut).reason == "seal_mismatch"
    assert audit.verify(lines[:-1]).reason == "missing_seal"
    assert audit.verify(lines, key=b"other").reason == "bad_signature"
    assert audit.verify(lines, head="0" * 64).reason == "head_mismatch"
    assert head == audit.verify(lines, head=head).head
