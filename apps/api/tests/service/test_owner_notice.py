"""The kernel emails the owner when an item waits on the owner, and once more after 24 h."""

import json
import sqlite3
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from team_kit_turn import TEAM_KIT_TURN

from cardea.service import owner_notice
from cardea.service.database import Database
from cardea.service.owner_notice import Notice

T0 = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
DAY = timedelta(hours=24)


class Store:
    """A kernel database whose `work` collection carries the team kit's turn block."""

    def __init__(self, path: Path) -> None:
        self.database = Database(path)
        self.database.migrate()
        self.engine = self.database.engine
        self.collection("work", TEAM_KIT_TURN)

    def read(self) -> AbstractContextManager[sa.Connection]:
        return self.database.read()

    def collection(self, name: str, turn: dict[str, Any] | None, namespace: str = "ns") -> None:
        spec: dict[str, Any] = {"terminal": ["done", "cancelled"]}
        if turn is not None:
            spec["turn"] = turn
        with closing(sqlite3.connect(self.database.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO collections(namespace,name,supervisor_id,generation,spec_json,"
                "spec_digest,created_at,updated_at) VALUES(?,?,'sup',1,?,'x',"
                "'2026-12-06T08:00:00+00:00','2026-12-06T08:00:00+00:00')",
                (namespace, name, json.dumps(spec)),
            )

    def add(
        self,
        record_id: str,
        data: dict[str, Any],
        state: str = "in_progress",
        collection: str = "work",
        namespace: str = "ns",
    ) -> None:
        with closing(sqlite3.connect(self.database.path, isolation_level=None)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO records(namespace,collection,record_id,data_json,state,version,"
                "created_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,1,'dev','2026-12-06T08:00:00+00:00',"
                "'2026-12-06T08:00:00+00:00')",
                (namespace, collection, record_id, json.dumps(data), state),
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


# A team organised differently: its owner is `boss`, and only `active` items are live.
OTHER_TURN: dict[str, Any] = {
    "values": ["maker", "boss"],
    "live_states": ["active"],
    "owner": {"value": "boss", "hand_to": "maker"},
}


def test_notices_follow_each_collections_owner_value_and_live_states(tmp_path: Path) -> None:
    store = Store(tmp_path / "f.db")
    store.collection("reviews", OTHER_TURN)
    store.add("rec-1", waiting(T0, "boss"), "active", "reviews")
    # The team kit's value is not this collection's owner, and `queued` is not live here.
    store.add("rec-2", waiting(T0, "owner"), "active", "reviews")
    store.add("rec-3", waiting(T0, "boss"), "queued", "reviews")
    # The team kit's collection: `owner` is its value, `approved` is live and `open` is not.
    store.add("rec-4", waiting(T0), "approved")
    store.add("rec-5", waiting(T0), "open")
    store.add("rec-6", waiting(T0, "boss"))
    sender = Sender()
    assert owner_notice.notify(store, sender, lambda: T0) == 2
    assert sorted(n.record_id for n in sender.sent) == ["rec-1", "rec-4"]
    assert owner_notice.notify(store, sender, lambda: T0 + DAY) == 2
    assert sorted(n.kind for n in sender.sent) == ["reminder", "reminder", "start", "start"]
    assert {r: "owner_notice" in store.data(r) for r in ("rec-2", "rec-3", "rec-5", "rec-6")} == {
        "rec-2": False,
        "rec-3": False,
        "rec-5": False,
        "rec-6": False,
    }


def test_a_collection_without_an_owner_block_is_never_noticed(tmp_path: Path) -> None:
    store = Store(tmp_path / "g.db")
    without_owner = {k: v for k, v in TEAM_KIT_TURN.items() if k != "owner"}
    store.collection("chores", without_owner)
    store.collection("notes", None)
    store.add("rec-1", waiting(T0), "in_progress", "chores")
    store.add("rec-2", waiting(T0), "in_progress", "notes")
    assert owner_notice.notify(store, Sender(), lambda: T0 + DAY) == 0
    assert "owner_notice" not in store.data("rec-1")


def test_a_deleted_collection_and_other_namespaces_are_handled_per_collection(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "h.db")
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE collections SET deleted_at='2026-12-06T08:30:00+00:00'")
    store.add("rec-1", waiting(T0))
    assert owner_notice.notify(store, Sender(), lambda: T0) == 0


def test_under_the_rate_limit_the_oldest_records_go_first_whatever_the_collections(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "i.db")
    store.collection("reviews", OTHER_TURN)
    # Created in this order; collection names and record ids sort the other way.
    store.add("rec-z", waiting(T0))
    store.add("rec-b", waiting(T0, "boss"), "active", "reviews")
    store.add("rec-a", waiting(T0))
    one = Sender(limit=1)
    assert owner_notice.notify(store, one, lambda: T0) == 1
    assert [n.record_id for n in one.sent] == ["rec-z"]
    two = Sender(limit=2)
    assert owner_notice.notify(store, two, lambda: T0 + timedelta(minutes=1)) == 1
    assert [n.record_id for n in two.sent] == ["rec-b"]


def test_every_namespace_is_noticed_under_its_own_collections(tmp_path: Path) -> None:
    store = Store(tmp_path / "j.db")
    store.collection("work", TEAM_KIT_TURN, namespace="other")
    store.add("rec-1", waiting(T0))
    store.add("rec-2", waiting(T0), namespace="other")
    # Collections are per namespace: `ns` has no `reviews`, so this record is nobody's.
    store.add("rec-3", waiting(T0), collection="reviews", namespace="other")
    sender = Sender()
    assert owner_notice.notify(store, sender, lambda: T0) == 2
    assert sorted((n.namespace, n.record_id) for n in sender.sent) == [
        ("ns", "rec-1"),
        ("other", "rec-2"),
    ]


def test_a_collection_whose_spec_does_not_parse_does_not_stop_the_others(tmp_path: Path) -> None:
    store = Store(tmp_path / "k.db")
    store.collection("odd", {**OTHER_TURN, "owner": {"value": "nobody", "hand_to": "maker"}})
    store.collection("garbled", OTHER_TURN)
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE collections SET spec_json='{' WHERE name='garbled'")
    store.add("rec-1", waiting(T0, "nobody"), "active", "odd")
    store.add("rec-2", waiting(T0, "boss"), "active", "garbled")
    store.add("rec-3", waiting(T0))
    sender = Sender()
    assert owner_notice.notify(store, sender, lambda: T0) == 1
    assert [n.record_id for n in sender.sent] == ["rec-3"]
