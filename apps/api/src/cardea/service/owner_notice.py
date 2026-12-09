"""The kernel emails the owner when an item waits on the owner (and once more later).

No agent has to remember it: a periodic job reads, in every collection whose `turn` block
names an owner (`turn.owner`, see `turn_spec.py`), the records in the block's `live_states`
whose `waiting_on` is the owner's `value`, and, through the optional email component, sends

* one notice when the wait starts (`waiting_since`), and
* one reminder when the item still waits `reminder_after` later.

What was sent is written to the item as `owner_notice` (`since`, `sent_at`, `reminded_at`),
tied to the `waiting_since` it answers: a new wait is a new notice, a wait that ends needs
nothing. A send is keyed by item, wait and kind, so a crash between the send and the
record repeats the same effect key and the provider dedups it. Notices are counted inside
the team's email rate limit; over it, the job waits for the next pass. A send that fails
leaves the item due and is tried again on the next pass.

The sender is an object with `send(notice) -> None` supplied by the email component; the
job does nothing without one (email not configured).
"""

import json
import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, Protocol

import sqlalchemy as sa
from pydantic import JsonValue

from cardea.service.needs_owner import Queue, queues
from cardea.service.records import append_history, journal, record_view

log = logging.getLogger("cardea.owner_notice")

FIELD = "owner_notice"
REMINDER_AFTER = timedelta(hours=24)
ACTOR = "kernel"


@dataclass(frozen=True)
class Notice:
    """One email to the owner. `kind` is `start` or `reminder`."""

    namespace: str
    record_id: str
    title: str
    kind: str
    waiting_since: str
    question: str
    effect_key: str


class Store(Protocol):
    """The kernel's database, as far as the job uses it."""

    engine: sa.Engine

    def read(self) -> AbstractContextManager[sa.Connection]: ...


class Sender(Protocol):
    """Supplied by the email component."""

    reminder_after: timedelta
    window: timedelta
    limit: int

    def send(self, notice: Notice) -> None: ...


def parse(stamp: object) -> datetime | None:
    """A stored timestamp as an aware datetime (naive means UTC); None when unreadable."""
    if not isinstance(stamp, str):
        return None
    try:
        value = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def due(data: Mapping[str, Any], owner: str, at: datetime, reminder_after: timedelta) -> str | None:
    """`start`, `reminder` or None for an item's data at time `at`; `owner` is the turn value
    that means the owner."""
    if data.get("waiting_on") != owner:
        return None
    since = data.get("waiting_since")
    if not isinstance(since, str):
        return None
    sent = data.get(FIELD)
    if not isinstance(sent, dict) or sent.get("since") != since:
        return "start"
    if sent.get("reminded_at"):
        return None
    began = parse(since)
    if began is None:
        return None
    return "reminder" if at - began >= reminder_after else None


def recorded(data: Mapping[str, Any], kind: str, since: str, at: datetime) -> dict[str, Any]:
    """`data` after a notice was sent."""
    old = data.get(FIELD)
    kept = dict(old) if isinstance(old, dict) and old.get("since") == since else {}
    kept["since"] = since
    kept["reminded_at" if kind == "reminder" else "sent_at"] = at.isoformat()
    return {**data, FIELD: kept}


def sent_within(rows: list[Mapping[str, Any]], at: datetime, window: timedelta) -> int:
    """How many notices (starts and reminders) the items record inside the window."""
    count = 0
    for data in rows:
        sent = data.get(FIELD)
        if not isinstance(sent, dict):
            continue
        for key in ("sent_at", "reminded_at"):
            moment = parse(sent.get(key))
            if moment is not None and at - moment < window:
                count += 1
    return count


class Item(NamedTuple):
    """A record of a collection that has an owner queue."""

    seq: int
    namespace: str
    record_id: str
    data: dict[str, Any]
    state: str | None
    queue: Queue


def notify(database: Store, sender: Sender, clock: Callable[[], datetime]) -> int:
    """One pass: send what is due, within the rate limit. Returns the notices sent."""
    at = clock()
    with database.read() as conn:
        everything = [
            Item(r[0], r[1], r[2], json.loads(r[3]), r[4], queue)
            for queue in queues(conn)
            for r in conn.exec_driver_sql(
                "SELECT seq,namespace,record_id,data_json,state FROM records "
                "WHERE namespace=? AND collection=?",
                (queue.namespace, queue.collection),
            )
        ]
    # Oldest record first, as one query over all of them gave: under the rate limit the same
    # items go first, whatever the collections are called.
    everything.sort(key=lambda item: item.seq)
    # The rate limit counts notices of every item, finished ones included.
    used = sent_within([i.data for i in everything], at, sender.window)
    sent = 0
    for seq, namespace, record_id, data, state, queue in everything:
        if state not in queue.turn.live_states:
            continue
        kind = due(data, queue.owner.value, at, sender.reminder_after)
        if kind is None:
            continue
        if used + sent >= sender.limit:
            log.warning("owner notices held back by the email rate limit")
            break
        since = str(data["waiting_since"])
        notice = Notice(
            namespace=namespace,
            record_id=record_id,
            title=str(data.get("title", record_id))[:200],
            kind=kind,
            waiting_since=since,
            question=str(data.get("owner_question", ""))[:1000],
            effect_key=f"owner-notice.{record_id}.{since}.{kind}",
        )
        try:
            sender.send(notice)
        except Exception as error:
            # The class name only: an error text may hold an address.
            log.warning("owner notice for %s failed: %s", record_id, type(error).__name__)
            continue
        sent += 1
        with database.engine.begin() as conn:
            _record(conn, seq, kind, since, clock())
    return sent


def _record(conn: sa.Connection, seq: int, kind: str, since: str, at: datetime) -> None:
    """Write the notice to the item like any record change: version, history and journal.

    The update is conditional on the version read; when another writer got there first
    the row is read again (a few times), so a sent notice is never left unrecorded."""
    for _ in range(5):
        row = conn.exec_driver_sql("SELECT * FROM records WHERE seq=?", (seq,)).mappings().first()
        if row is None:
            return
        old = record_view(row)
        data = recorded(json.loads(row["data_json"]), kind, since, at)
        version = int(row["version"]) + 1
        stamp = at.isoformat()
        done = conn.exec_driver_sql(
            "UPDATE records SET data_json=?,version=?,updated_at=? WHERE seq=? AND version=?",
            (json.dumps(data), version, stamp, seq, row["version"]),
        )
        if done.rowcount != 1:
            continue
        new = {**old, "data": data, "version": version, "updated_at": stamp}
        detail: dict[str, JsonValue] = {"owner_notice": kind}
        namespace = str(row["namespace"])
        append_history(conn, namespace, "updated", ACTOR, None, None, old, new, detail)
        journal(conn, namespace, "updated", new, ACTOR, None, at, detail)
        return
    log.warning("owner notice for seq %s sent but not recorded (version conflicts)", seq)
