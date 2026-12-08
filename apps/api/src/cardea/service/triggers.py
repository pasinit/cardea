"""Time triggers (ADR-024): host-owner installation and one admission per scheduled slot.

DBOS owns the clock: one DBOS schedule runs `Scheduler.tick` once a minute. A tick
decides each trigger's newest due slot and, in one SQLite transaction, admits it
through `Kernel.admit_scheduled` and records the outcome and `last_slot`. A crash
before that commit leaves nothing; a crash after it leaves a decided slot. The slot
request ID `<trigger_id>.<slot>` additionally makes a repeated admission return the
existing task.

Event triggers (ADR-035) share installation and history here; the scheduler skips them,
and `events.deliver` admits them per signed inbound event.
"""

import json
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import rfc8785
import sqlalchemy as sa
from pydantic import ValidationError

from cardea.kernel.lifecycle import ContractError
from cardea.kernel.store import StoreError
from cardea.service import spend
from cardea.service.database import Fault, borrow
from cardea.service.harnesses import Catalog, check_harness_grants, check_selection
from cardea.service.models import (
    DEFAULT_MAX_TASK_REQUEST_BYTES,
    AgentRunRequest,
    TaskRequest,
    TriggerSpec,
    now,
    request_size,
)
from cardea.service.operations import Registry, check_context
from cardea.service.schedule import Decision, decide, slot_key

if TYPE_CHECKING:
    from cardea.service.kernel import Kernel


class MemberBusy(Fault):
    """A group member already has an unfinished run (ADR-034 decision 1.4)."""

    def __init__(self, task_id: str) -> None:
        super().__init__("member_busy", "The member's previous run is unfinished", 409)
        self.task_id = task_id


log = logging.getLogger(__name__)


def digest(spec: TriggerSpec) -> str:
    document = spec.model_dump(mode="json")
    # Time triggers keep the digest they had before event triggers existed (ADR-035).
    if document.get("event") is None:
        document.pop("event", None)
    # Earlier triggers keep their digest: it omits a null `journal` (ADR-034 slice 7).
    if document.get("journal") is None:
        document.pop("journal", None)
    return sha256(rfc8785.dumps(document)).hexdigest()


def _event(
    conn: sa.Connection,
    trigger_id: str,
    kind: str,
    at: datetime,
    *,
    slot: datetime | None = None,
    task_id: str | None = None,
    code: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.exec_driver_sql(
        "INSERT INTO trigger_events(trigger_id,kind,slot,task_id,code,detail_json,at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            trigger_id,
            kind,
            slot.isoformat() if slot else None,
            task_id,
            code,
            json.dumps(detail or {}, sort_keys=True),
            at.isoformat(),
        ),
    )


def check_size(request: TaskRequest, limit: int) -> None:
    """The host owner's task-request size cap (`max_task_request_bytes`)."""
    if request_size(request) > limit:
        raise Fault("request_too_large", f"Task request exceeds {limit} bytes", 413)


def install(
    conn: sa.Connection,
    specs: Sequence[TriggerSpec],
    operations: Registry,
    at: datetime,
    max_task_request_bytes: int = DEFAULT_MAX_TASK_REQUEST_BYTES,
    harnesses: Catalog | None = None,
) -> None:
    """Replace the host-owned trigger set inside the provisioning transaction.

    Supervisor-managed triggers (ADR-029) are neither replaced nor removed here.
    """
    seen: set[str] = set()
    for spec in specs:
        if spec.trigger_id in seen:
            raise Fault("trigger_duplicate", "Trigger IDs must be unique")
        seen.add(spec.trigger_id)
        upsert(
            conn,
            spec,
            operations,
            at,
            managed_by="host",
            max_task_request_bytes=max_task_request_bytes,
            harnesses=harnesses,
        )
    for row in conn.exec_driver_sql(
        "SELECT trigger_id FROM triggers WHERE removed=0 AND managed_by='host'"
    ).all():
        if row[0] not in seen:
            remove(conn, row[0], at)


def upsert(
    conn: sa.Connection,
    spec: TriggerSpec,
    operations: Registry,
    at: datetime,
    *,
    managed_by: str,
    max_task_request_bytes: int = DEFAULT_MAX_TASK_REQUEST_BYTES,
    harnesses: Catalog | None = None,
) -> str:
    """Install or update one trigger; returns the history kind recorded (or "unchanged")."""
    if not conn.exec_driver_sql(
        "SELECT 1 FROM principals WHERE principal_id=?", (spec.supervisor_id,)
    ).first():
        raise Fault("unknown_principal", "Trigger supervisor is not provisioned")
    request = spec.request(f"{spec.trigger_id}.{slot_key(at)}")
    check_size(request, max_task_request_bytes)
    operations.check_grants(request.grants)
    check_harness_grants(harnesses, request.grants, required=False)
    check_selection(harnesses, request)
    if isinstance(request, AgentRunRequest):
        for call in request.context:
            check_context(operations, call.operation)
    if spec.event is not None:
        from cardea.service.events import load_secrets

        # Fail at install, not at the first delivery, when the secret is unusable.
        load_secrets(spec.event.secret_file)
    old = (
        conn.exec_driver_sql("SELECT * FROM triggers WHERE trigger_id=?", (spec.trigger_id,))
        .mappings()
        .first()
    )
    definition, checksum = spec.model_dump_json(), digest(spec)
    if old is None:
        conn.exec_driver_sql(
            "INSERT INTO triggers(trigger_id,supervisor_id,namespace,definition_json,"
            "definition_sha256,enabled,removed,anchor,last_slot,updated_at,managed_by,kind) "
            "VALUES (?,?,?,?,?,?,0,?,NULL,?,?,?)",
            (
                spec.trigger_id,
                spec.supervisor_id,
                request.namespace,
                definition,
                checksum,
                int(spec.enabled),
                at.isoformat(),
                at.isoformat(),
                managed_by,
                spec.kind,
            ),
        )
        _event(conn, spec.trigger_id, "installed", at, detail={"sha256": checksum})
        if spec.journal is not None:
            _restart_cursor(conn, spec.trigger_id, at)
        return "installed"
    if old["managed_by"] != managed_by:
        raise Fault("trigger_owner", "Trigger is managed by another owner", 409)
    if old["supervisor_id"] != spec.supervisor_id:
        raise Fault("trigger_immutable", "Install a new trigger to change its supervisor")
    if old["kind"] != spec.kind:
        raise Fault("trigger_immutable", "Install a new trigger to change its kind")
    if old["definition_sha256"] == checksum and not old["removed"]:
        return "unchanged"
    # Slots while disabled or removed are not caught up: re-enabling restarts the
    # anchor, so only slots after this change can be admitted.
    restarted = spec.enabled and (old["removed"] or not old["enabled"])
    conn.exec_driver_sql(
        "UPDATE triggers SET namespace=?,definition_json=?,definition_sha256=?,enabled=?,"
        "removed=0,anchor=?,updated_at=? WHERE trigger_id=?",
        (
            request.namespace,
            definition,
            checksum,
            int(spec.enabled),
            at.isoformat() if restarted else old["anchor"],
            at.isoformat(),
            spec.trigger_id,
        ),
    )
    kind = (
        "enabled" if restarted else "disabled" if old["enabled"] and not spec.enabled else "updated"
    )
    _event(conn, spec.trigger_id, kind, at, detail={"sha256": checksum})
    if spec.journal is not None and restarted:
        # Like a re-enabled time trigger's anchor: events while it was off are not replayed.
        _restart_cursor(conn, spec.trigger_id, at)
    return kind


def _restart_cursor(conn: sa.Connection, trigger_id: str, at: datetime) -> None:
    """Start a journal trigger at the journal's current end (ADR-034 slice 7)."""
    end = conn.exec_driver_sql("SELECT COALESCE(MAX(cursor),0) FROM events").scalar_one()
    conn.exec_driver_sql(
        "INSERT INTO journal_trigger_cursors(trigger_id,cursor,pending_cursor,updated_at) "
        "VALUES (?,?,NULL,?) ON CONFLICT(trigger_id) DO UPDATE SET cursor=MAX(cursor,"
        "excluded.cursor),pending_cursor=NULL,updated_at=excluded.updated_at",
        (trigger_id, int(end), at.isoformat()),
    )


def remove(conn: sa.Connection, trigger_id: str, at: datetime) -> None:
    conn.exec_driver_sql(
        "UPDATE triggers SET removed=1,enabled=0,updated_at=? WHERE trigger_id=?",
        (at.isoformat(), trigger_id),
    )
    _event(conn, trigger_id, "removed", at)


class Scheduler:
    """Evaluates installed triggers; never raises for a single trigger's failure."""

    def __init__(self, kernel: "Kernel", clock: Callable[[], datetime] = now) -> None:
        self.kernel = kernel
        self.clock = clock

    def tick(self) -> dict[str, str]:
        with self.kernel.database.read() as conn:
            ids = [
                str(row[0])
                for row in conn.exec_driver_sql(
                    "SELECT trigger_id FROM triggers WHERE enabled=1 AND removed=0 "
                    "AND kind='time' ORDER BY trigger_id"
                )
            ]
        outcomes: dict[str, str] = {}
        for trigger_id in ids:
            try:
                outcomes[trigger_id] = self.evaluate(trigger_id)
            except Exception:
                # A broken trigger must not stop the others; the next tick retries it.
                log.exception("trigger evaluation failed", extra={"code": trigger_id})
                outcomes[trigger_id] = "error"
        from cardea.service.claims import upkeep

        # Claim expiry and follow-up wakes share the one clock (ADR-034 decision 2.4).
        upkeep(self.kernel, self.clock())
        from cardea.service.groups import reconcile_all

        # Group drains converge on the same clock (ADR-034 decision 1.5).
        reconcile_all(self.kernel, self.clock())
        from cardea.service.objectives import upkeep as objective_upkeep

        # Rounds nobody decided by their deadline fail on it (ADR-045 decision 6). Appended
        # after the steps above: it runs inside this one DBOS step, so no step is added.
        objective_upkeep(self.kernel, self.clock())
        return outcomes

    def _state(self, conn: sa.Connection, trigger_id: str) -> sa.RowMapping | None:
        return (
            conn.exec_driver_sql(
                "SELECT * FROM triggers WHERE trigger_id=? AND enabled=1 AND removed=0 "
                "AND kind='time'",
                (trigger_id,),
            )
            .mappings()
            .first()
        )

    def evaluate(self, trigger_id: str) -> str:
        at = self.clock()
        with self.kernel.database.read() as conn:
            state = self._state(conn, trigger_id)
        if state is None:
            return "inactive"
        spec = TriggerSpec.model_validate_json(state["definition_json"])
        assert spec.schedule and spec.timezone and spec.misfire, "time trigger"
        after = datetime.fromisoformat(state["last_slot"] or state["anchor"])
        decision = decide(spec.schedule, spec.timezone, spec.misfire, spec.grace_seconds, after, at)
        if decision.slot is None:
            return "idle"
        self.kernel.fault("trigger.slot_computed")
        expected = (state["definition_sha256"], state["anchor"], state["last_slot"])
        try:
            with self.kernel.database.engine.begin() as conn, borrow(conn) as tx:
                if not self._current(conn, trigger_id, expected):
                    return "stale"
                self._record_missed(conn, trigger_id, decision, at)
                outcome = "missed"
                if decision.admit:
                    request = spec.request(f"{trigger_id}.{slot_key(decision.slot)}", decision.slot)
                    view = self.kernel.admit_scheduled(
                        conn,
                        tx,
                        spec.supervisor_id,
                        request,
                        {"trigger_id": trigger_id, "slot": decision.slot.isoformat()},
                    )
                    _event(
                        conn,
                        trigger_id,
                        "admitted",
                        at,
                        slot=decision.slot,
                        task_id=view.task.task_id,
                        detail={"late": decision.late},
                    )
                    outcome = "admitted"
                self._advance(conn, trigger_id, decision.slot)
                self.kernel.fault("trigger.before_commit")
        except MemberBusy as busy:
            # One run per group member at a time (ADR-034 decision 1.4): the slot is
            # recorded against the unfinished run and closed, not admitted.
            with self.kernel.database.engine.begin() as conn:
                if not self._current(conn, trigger_id, expected):
                    return "stale"
                self._record_missed(conn, trigger_id, decision, at)
                _event(
                    conn,
                    trigger_id,
                    "coalesced",
                    at,
                    slot=decision.slot,
                    task_id=busy.task_id,
                    code=busy.code,
                )
                self._advance(conn, trigger_id, decision.slot)
            return "coalesced"
        except (Fault, ValidationError, StoreError, ContractError) as error:
            code = (
                error.code
                if isinstance(error, Fault)
                else "invalid_template"
                if isinstance(error, ValidationError)
                else str(error.code)
            )
            # The admission rolled back. Record the refusal and close the slot so a
            # revoked or broken trigger cannot retry the same slot every minute.
            with self.kernel.database.engine.begin() as conn:
                if not self._current(conn, trigger_id, expected):
                    return "stale"
                self._record_missed(conn, trigger_id, decision, at)
                _event(conn, trigger_id, "failed", at, slot=decision.slot, code=code)
                self._advance(conn, trigger_id, decision.slot)
                if code == "budget_exhausted" and isinstance(error, Fault):
                    with borrow(conn) as tx:
                        spend.notify_refused(
                            conn,
                            tx,
                            self.kernel.runtime_id,
                            spec.template.get("agent_id"),
                            error.message,
                            at,
                        )
            log.warning("trigger admission refused", extra={"code": code, "reason": trigger_id})
            return "failed"
        self.kernel.fault("trigger.after_commit")
        return outcome

    def _current(
        self, conn: sa.Connection, trigger_id: str, expected: tuple[str, str, str | None]
    ) -> bool:
        state = self._state(conn, trigger_id)
        return (
            state is not None
            and (
                state["definition_sha256"],
                state["anchor"],
                state["last_slot"],
            )
            == expected
        )

    def _record_missed(
        self, conn: sa.Connection, trigger_id: str, decision: Decision, at: datetime
    ) -> None:
        if not decision.missed:
            return
        assert decision.first_missed is not None and decision.last_missed is not None
        _event(
            conn,
            trigger_id,
            "missed",
            at,
            detail={
                "count": decision.missed,
                "count_capped": decision.missed_capped,
                "first": decision.first_missed.isoformat(),
                "last": decision.last_missed.isoformat(),
            },
        )

    def _advance(self, conn: sa.Connection, trigger_id: str, slot: datetime) -> None:
        conn.exec_driver_sql(
            "UPDATE triggers SET last_slot=? WHERE trigger_id=?", (slot.isoformat(), trigger_id)
        )
