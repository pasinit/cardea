"""Turn reminders: wake the member whose turn it is on a work item that has waited too long.

An item records whose turn it is (`waiting_on`, `waiting_since`, see `waiting`). The event
that moved the turn wakes that role once; if that run fails, or ends without acting, nothing
wakes it again, and the holder waits with no end (2026-12-05: a developer waited on the
team lead for four hours while the lead's runs failed). So the per-minute tick admits one
reminder run for the first active member of the waited-on role's pool for every
`REMIND_SECONDS` an item has waited, at most `MAX_REMINDERS` per turn. The request ID names
the item, the turn and the interval, so admission is idempotent: a tick that finds the member
busy simply tries again, and a later tick admits nothing twice. Roles without a pool here
(the owner, the merger, a developer: its claim follow-ups wake it) get no reminder.
"""

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from cardea.service.database import Fault, borrow
from cardea.service.models import TriggerSpec

if TYPE_CHECKING:
    from cardea.service.kernel import Kernel

log = logging.getLogger(__name__)
REMIND_SECONDS = 3600
MAX_REMINDERS = 6
LIMIT = 64
UNFINISHED = "t.state NOT IN ('succeeded','failed','cancelled')"


def reminder_request_id(member: str, record_id: str, since: str, n: int) -> str:
    # `since` identifies the turn; its digits keep the ID within the identifier alphabet.
    stamp = "".join(ch for ch in since if ch.isdigit())[:14]
    return f"{member}.turn.{record_id}.{stamp}.{n}"


def interval(since: datetime, at: datetime) -> int:
    """Which reminder is due: 0 before the first interval has passed."""
    return min(int((at - since).total_seconds() // REMIND_SECONDS), MAX_REMINDERS)


def reminders(kernel: "Kernel", at: datetime) -> list[str]:
    """Admit the due reminder for each item waiting on a role; returns the tasks admitted."""
    with kernel.database.read() as conn:
        rows = conn.exec_driver_sql(
            "SELECT r.namespace, r.record_id, json_extract(r.data_json,'$.waiting_on'), "
            "json_extract(r.data_json,'$.waiting_since'), r.holder "
            "FROM records r WHERE r.collection='work' AND r.state IN ('in_progress','in_review') "
            "AND json_extract(r.data_json,'$.waiting_on') IN ('tl','pe','ux') "
            "ORDER BY r.seq LIMIT ?",
            (LIMIT,),
        ).all()
    admitted: list[str] = []
    for namespace, record_id, role, since, holder in rows:
        try:
            started = datetime.fromisoformat(str(since))
        except ValueError:
            continue
        n = interval(started, at)
        if n < 1:
            continue
        member = _member(kernel, str(namespace), str(role), holder)
        if member is None:
            continue
        task = _remind(kernel, member, str(record_id), str(role), str(since), n)
        if task is not None:
            admitted.append(task)
    return admitted


def _member(kernel: "Kernel", namespace: str, role: str, holder: object) -> str | None:
    """The first active member of the role's pool in the holder's group (or any group in the
    namespace when the item has no holder)."""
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
            (namespace, role, group, group),
        ).first()
    return str(row[0]) if row else None


def _remind(
    kernel: "Kernel", member: str, record_id: str, role: str, since: str, n: int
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
                {"turn": f"work/{record_id}", "waiting_on": role, "reminder": str(n)},
            )
            return view.task.task_id
    except Fault as refused:
        log.warning("turn reminder refused", extra={"code": refused.code, "reason": member})
        return None
