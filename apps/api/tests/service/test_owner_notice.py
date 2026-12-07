"""The kernel emails the owner when an item waits on the owner, and once more after 24 h."""

import json
import sqlite3
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from cardea.service import owner_notice
from cardea.service.database import Database
from cardea.service.owner_notice import Notice

T0 = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
DAY = timedelta(hours=24)


class Store:
    def __init__(self, path: Path) -> None:
        self.database = Database(path)
        self.database.migrate()
        self.engine = self.database.engine

    def read(self) -> AbstractContextManager[sa.Connection]:
        return self.database.read()

    def add(self, record_id: str, data: dict[str, Any], state: str = "in_progress") -> None:
        with closing(sqlite3.connect(self.database.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO records(namespace,collection,record_id,data_json,state,version,"
                "created_by,created_at,updated_at) "
                "VALUES('ns','work',?,?,?,1,'dev','2026-12-06T08:00:00+00:00',"
                "'2026-12-06T08:00:00+00:00')",
                (record_id, json.dumps(data), state),
            )

    def version(self, record_id: str) -> int:
        with self.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT version FROM records WHERE record_id=?", (record_id,)
            ).one()
        return int(row[0])

    def data(self, record_id: str) -> dict[str, Any]:
        with self.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT data_json FROM records WHERE record_id=?", (record_id,)
            ).one()
        found: dict[str, Any] = json.loads(row[0])
        return found


class Sender:
    reminder_after = DAY
    window = timedelta(days=1)

    def __init__(self, limit: int = 10, fail: bool = False) -> None:
        self.limit = limit
        self.fail = fail
        self.sent: list[Notice] = []

    def send(self, notice: Notice) -> None:
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(notice)


def waiting(since: datetime, on: str = "owner") -> dict[str, Any]:
    return {"title": "Mock", "waiting_on": on, "waiting_since": since.isoformat()}


def test_one_notice_at_the_start_and_one_reminder_after_a_day(tmp_path: Path) -> None:
    store = Store(tmp_path / "a.db")
    store.add("rec-1", waiting(T0))
    sender = Sender()
    assert owner_notice.notify(store, sender, lambda: T0 + timedelta(minutes=1)) == 1
    assert owner_notice.notify(store, sender, lambda: T0 + timedelta(hours=5)) == 0
    assert owner_notice.notify(store, sender, lambda: T0 + DAY) == 1
    assert owner_notice.notify(store, sender, lambda: T0 + 3 * DAY) == 0
    assert [n.kind for n in sender.sent] == ["start", "reminder"]
    assert sender.sent[0].effect_key != sender.sent[1].effect_key
    # Each record is a versioned change with history, not a silent write.
    assert store.version("rec-1") == 3
    with store.engine.begin() as conn:
        kinds = conn.exec_driver_sql(
            "SELECT kind FROM record_events WHERE record_id='rec-1' ORDER BY version"
        ).all()
    assert [k[0] for k in kinds] == ["updated", "updated"]


def test_other_turns_and_finished_items_send_nothing(tmp_path: Path) -> None:
    store = Store(tmp_path / "b.db")
    store.add("rec-1", waiting(T0, "dev"))
    store.add("rec-2", waiting(T0), state="done")
    store.add("rec-3", {"title": "no turn"})
    sender = Sender()
    assert owner_notice.notify(store, sender, lambda: T0 + DAY) == 0


def test_a_new_wait_is_a_new_notice(tmp_path: Path) -> None:
    store = Store(tmp_path / "c.db")
    store.add("rec-1", waiting(T0))
    sender = Sender(limit=10)
    owner_notice.notify(store, sender, lambda: T0)
    later = T0 + 5 * DAY
    data = store.data("rec-1")
    data.update(waiting(later))
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE records SET data_json=?", (json.dumps(data),))
    assert owner_notice.notify(store, sender, lambda: later) == 1
    assert sender.sent[-1].kind == "start"


def test_a_failed_send_is_retried_and_the_rate_limit_holds_notices_back(tmp_path: Path) -> None:
    store = Store(tmp_path / "d.db")
    store.add("rec-1", waiting(T0))
    store.add("rec-2", waiting(T0))
    down = Sender(fail=True)
    assert owner_notice.notify(store, down, lambda: T0) == 0
    assert "owner_notice" not in store.data("rec-1")
    one = Sender(limit=1)
    assert owner_notice.notify(store, one, lambda: T0) == 1
    assert owner_notice.notify(store, one, lambda: T0 + timedelta(hours=1)) == 0
    # The window passes: the held-back item gets its notice.
    assert owner_notice.notify(store, one, lambda: T0 + DAY + timedelta(hours=1)) >= 1


def test_the_rate_limit_counts_finished_items_and_naive_stamps_do_not_abort(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "e.db")
    finished = waiting(T0)
    finished["owner_notice"] = {"since": T0.isoformat(), "sent_at": "2026-12-06T09:00:00"}
    store.add("rec-1", finished, state="done")
    store.add("rec-2", waiting(T0))
    sender = Sender(limit=1)
    assert owner_notice.notify(store, sender, lambda: T0 + timedelta(hours=1)) == 0
