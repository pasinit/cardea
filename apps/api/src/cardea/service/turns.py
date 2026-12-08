"""Turn reminders: wake the member whose turn it is on a record that has waited too long.

A record records whose turn it is (`waiting_on`, `waiting_since`, see `waiting`). The event
that moved the turn wakes that holder once; if that run fails, or ends without acting, nothing
wakes it again, and the holder waits with no end (2026-12-05: a developer waited on the
team lead for four hours while the lead's runs failed). So the per-minute tick admits one
reminder run for the first active member of the waited-on value's pool for every
`reminders.every_seconds` a record has waited, at most `reminders.max` per turn. The request
ID names the record, the turn and the interval, so admission is idempotent: a tick that finds
the member busy simply tries again, and a later tick admits nothing twice.

The collection's `turn.reminders` (ADR-046) says which values are reminded and which pool each
one wakes; a collection without it, and a turn value without a pool (the owner, a merger, a
developer: its claim follow-ups wake it), gets no reminder.
"""

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from cardea.service.database import Fault, borrow
from cardea.service.models import TriggerSpec
from cardea.service.records import load_spec
from cardea.service.turn_spec import Reminders

if TYPE_CHECKING:
    from cardea.service.kernel import Kernel

log = logging.getLogger(__name__)
LIMIT = 64
UNFINISHED = "t.state NOT IN ('succeeded','failed','cancelled')"


def reminder_request_id(member: str, record_id: str, since: str, n: int) -> str:
    # `since` identifies the turn; its digits keep the ID within the identifier alphabet.
    stamp = "".join(ch for ch in since if ch.isdigit())[:14]
    return f"{member}.turn.{record_id}.{stamp}.{n}"


def interval(since: datetime, at: datetime, reminders: Reminders) -> int:
    """Which reminder is due: 0 before the first interval has passed."""
    return min(int((at - since).total_seconds() // reminders.every_seconds), reminders.max)


def reminders(kernel: "Kernel", at: datetime) -> list[str]:
    """Admit the due reminder for each record waiting on a value with a pool, in every
    collection that configures reminders; returns the tasks admitted."""
    with kernel.database.read() as conn:
        configured = [
            (str(namespace), str(name), turn)
            for namespace, name, text in conn.exec_driver_sql(
                "SELECT namespace,name,spec_json FROM collections WHERE deleted_at IS NULL "
                "AND json_extract(spec_json,'$.turn.reminders') IS NOT NULL "
                "ORDER BY namespace,name"
            )
            if (turn := load_spec(text).turn) is not None
        ]
        due = []
        for namespace, name, spec in configured:
            assert spec.reminders is not None
            states, values = spec.board_states, list(spec.reminders.pools)
            rows = conn.exec_driver_sql(
                "SELECT r.record_id,json_extract(r.data_json,'$.waiting_on'),"
                "json_extract(r.data_json,'$.waiting_since'),r.holder "
                "FROM records r WHERE r.namespace=? AND r.collection=? "
                f"AND r.state IN ({','.join('?' * len(states))}) "
                f"AND json_extract(r.data_json,'$.waiting_on') IN ({','.join('?' * len(values))}) "
                "ORDER BY r.seq LIMIT ?",
                (namespace, name, *states, *values, LIMIT),
            ).all()
            due += [(namespace, name, spec.reminders, *row) for row in rows]
    admitted: list[str] = []
    for namespace, collection, config, record_id, value, since, holder in due:
        try:
            started = datetime.fromisoformat(str(since))
        except ValueError:
            continue
        n = interval(started, at, config)
        if n < 1:
            continue
        member = _member(kernel, namespace, config.pools[str(value)], holder)
        if member is None:
            continue
        task = _remind(kernel, member, collection, str(record_id), str(value), str(since), n)
        if task is not None:
            admitted.append(task)
    return admitted


def _member(kernel: "Kernel", namespace: str, pool: str, holder: object) -> str | None:
    """The first active member of the pool in the holder's group (or any group in the
    namespace when the record has no holder)."""
    with kernel.database.read() as conn:
        group = None
        if holder is not None:
            found = conn.exec_driver_sql(
                "SELECT group_name FROM group_members WHERE principal_id=?", (str(holder),)
            ).first()
            group = found[0] if found else None
        row = conn.exec_driver_sql(
            "SELECT principal_id FROM group_members WHERE namespace=? AND pool=? "
            "AND state='active' AND (? IS NULL OR group_name=?) ORDER BY ordinal LIMIT 1",
            (namespace, pool, group, group),
        ).first()
    return str(row[0]) if row else None


def _remind(
    kernel: "Kernel",
    member: str,
    collection: str,
    record_id: str,
    value: str,
    since: str,
    n: int,
) -> str | None:
    """Admit reminder `n` unless the member is busy; an existing one is not admitted again."""
    request_id = reminder_request_id(member, record_id, since, n)
    try:
        with kernel.database.engine.begin() as conn, borrow(conn) as tx:
            busy = conn.exec_driver_sql(
                "SELECT 1 FROM task_bindings b JOIN tasks t USING(task_id) "
                f"WHERE b.agent_id=? AND {UNFINISHED} LIMIT 1",
                (member,),
            ).first()
            trigger = conn.exec_driver_sql(
                "SELECT definition_json FROM triggers WHERE trigger_id LIKE ? "
                "AND removed=0 AND kind IN ('time','journal') "
                "ORDER BY length(trigger_id), trigger_id LIMIT 1",
                (f"{member}.t%",),
            ).first()
            if busy is not None or trigger is None:
                return None
            spec = TriggerSpec.model_validate_json(trigger[0])
            seen = conn.exec_driver_sql(
                "SELECT 1 FROM task_bindings WHERE agent_id=? AND request_id=? LIMIT 1",
                (member, request_id),
            ).first()
            if seen is not None:
                return None
            view = kernel.admit_scheduled(
                conn,
                tx,
                spec.supervisor_id,
                spec.request(request_id),
                {"turn": f"{collection}/{record_id}", "waiting_on": value, "reminder": str(n)},
            )
            return view.task.task_id
    except Fault as refused:
        log.warning("turn reminder refused", extra={"code": refused.code, "reason": member})
        return None
