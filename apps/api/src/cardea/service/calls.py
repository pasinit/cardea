"""Model-proxy and egress call records (ADR-043).

Each request the model proxy answers or refuses is a `model_calls` row, and each request to an
egress upstream an `egress_calls` row, written in one transaction with a journal event. A row
holds a task, an attempt, a model or upstream, sizes, a status and a duration: no content and
no key (`secret` is the bound secret's name). The model rows are the run's metered spend:
an attempt that went through the proxy costs the sum of its rows, in place of the figure its
harness reports (ADR-033), and the next request is refused once the run's rows add up to its
budget.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

import sqlalchemy as sa

from cardea.service.database import Database, borrow
from cardea.service.models import now

EVENTS = "kernel.credentials"
MODEL_EVENT = "model.called"
EGRESS_EVENT = "egress.called"
# The kernel's own refusals one attempt may write rows for; past it they are counted in one.
REFUSAL_ROWS = 100
SUPPRESSED = "refusals_suppressed"
EPSILON = 1e-9


@dataclass(frozen=True)
class Tokens:
    """What the provider reported for one message (`usage`)."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0


@dataclass(frozen=True)
class ModelCall:
    task_id: str
    attempt: int
    namespace: str
    endpoint: str
    model: str
    secret: str
    tokens: Tokens
    cost_usd: float | None
    status: int
    outcome: str
    duration_ms: int


@dataclass(frozen=True)
class EgressCall:
    task_id: str
    attempt: int
    namespace: str
    upstream: str
    method: str
    path: str
    status: int
    outcome: str
    bytes_sent: int
    bytes_received: int
    duration_ms: int


def record_model(database: Database, call: ModelCall, at: datetime | None = None) -> None:
    stamp = (at or now()).isoformat()
    with database.engine.begin() as conn, borrow(conn) as tx:
        conn.exec_driver_sql(
            "INSERT INTO model_calls(task_id,attempt,namespace,endpoint,model,secret,"
            "input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,cost_usd,status,"
            "outcome,duration_ms,at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                call.task_id,
                call.attempt,
                call.namespace,
                call.endpoint,
                call.model,
                call.secret,
                call.tokens.input,
                call.tokens.output,
                call.tokens.cache_read,
                call.tokens.cache_write,
                call.cost_usd,
                call.status,
                call.outcome,
                call.duration_ms,
                stamp,
            ),
        )
        runtime = conn.exec_driver_sql(
            "SELECT runtime_id FROM task_bindings WHERE task_id=?", (call.task_id,)
        ).scalar_one()
        tx.append_event(
            namespace=EVENTS,
            event_type=MODEL_EVENT,
            producer_id=str(runtime),
            correlation_id=f"{call.task_id}.{call.attempt}",
            task_id=call.task_id,
            at=now(),
            payload={
                "attempt": call.attempt,
                "endpoint": call.endpoint,
                "model": call.model,
                "secret": call.secret,
                "input_tokens": call.tokens.input,
                "output_tokens": call.tokens.output,
                "cache_read_tokens": call.tokens.cache_read,
                "cache_write_tokens": call.tokens.cache_write,
                "cost_usd": call.cost_usd,
                "status": call.status,
                "outcome": call.outcome,
            },
        )


def record_egress(database: Database, call: EgressCall, at: datetime | None = None) -> None:
    stamp = (at or now()).isoformat()
    with database.engine.begin() as conn, borrow(conn) as tx:
        conn.exec_driver_sql(
            "INSERT INTO egress_calls(task_id,attempt,namespace,upstream,method,path,status,"
            "outcome,bytes_sent,bytes_received,duration_ms,at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                call.task_id,
                call.attempt,
                call.namespace,
                call.upstream,
                call.method,
                call.path,
                call.status,
                call.outcome,
                call.bytes_sent,
                call.bytes_received,
                call.duration_ms,
                stamp,
            ),
        )
        runtime = conn.exec_driver_sql(
            "SELECT runtime_id FROM task_bindings WHERE task_id=?", (call.task_id,)
        ).scalar_one()
        tx.append_event(
            namespace=EVENTS,
            event_type=EGRESS_EVENT,
            producer_id=str(runtime),
            correlation_id=f"{call.task_id}.{call.attempt}",
            task_id=call.task_id,
            at=now(),
            payload={
                "attempt": call.attempt,
                "upstream": call.upstream,
                "method": call.method,
                "path": call.path,
                "status": call.status,
                "outcome": call.outcome,
                "bytes_sent": call.bytes_sent,
                "bytes_received": call.bytes_received,
            },
        )


def spent(conn: sa.Connection, task_id: str) -> float:
    """What the run's proxied model calls cost so far, across its attempts."""
    return float(
        conn.exec_driver_sql(
            "SELECT COALESCE(SUM(cost_usd),0) FROM model_calls WHERE task_id=?", (task_id,)
        ).scalar_one()
    )


def attempt_cost(conn: sa.Connection, task_id: str, attempt: int) -> float | None:
    """What one attempt's proxied calls cost: 0 for an attempt that made none, and None when
    a call that reached the provider could not be priced."""
    cost, unpriced = conn.exec_driver_sql(
        "SELECT COALESCE(SUM(cost_usd),0),COALESCE(SUM(cost_usd IS NULL),0) "
        "FROM model_calls WHERE task_id=? AND attempt=?",
        (task_id, attempt),
    ).one()
    return None if unpriced else round(float(cost), 6)


class Recorder:
    """Writes one attempt's call records. A session that keeps being refused (a loop) cannot
    grow the journal without bound: past `limit` refusals, the first extra writes one row
    (and event) saying so and the rest only add to that row's `calls`."""

    def __init__(self, database: Database, limit: int | None = None) -> None:
        self.database = database
        self.limit = REFUSAL_ROWS if limit is None else limit
        self._refused = {"model_calls": 0, "egress_calls": 0}
        self._lock = threading.Lock()

    def _verdict(self, table: str, refused: bool) -> str:
        if not refused:
            return "record"
        with self._lock:
            self._refused[table] += 1
            seen = self._refused[table]
        return "record" if seen <= self.limit else "first" if seen == self.limit + 1 else "again"

    def _count(self, table: str, task_id: str, attempt: int) -> None:
        with self.database.engine.begin() as conn:
            conn.exec_driver_sql(
                f"UPDATE {table} SET calls=calls+1 WHERE task_id=? AND attempt=? AND outcome=?",
                (task_id, attempt, SUPPRESSED),
            )

    def model(self, call: ModelCall, refused: bool = False) -> None:
        verdict = self._verdict("model_calls", refused)
        if verdict == "again":
            self._count("model_calls", call.task_id, call.attempt)
        else:
            record_model(
                self.database, call if verdict == "record" else replace(call, outcome=SUPPRESSED)
            )

    def egress(self, call: EgressCall, refused: bool = False) -> None:
        verdict = self._verdict("egress_calls", refused)
        if verdict == "again":
            self._count("egress_calls", call.task_id, call.attempt)
        else:
            record_egress(
                self.database, call if verdict == "record" else replace(call, outcome=SUPPRESSED)
            )


class BudgetExceeded(Exception):
    """The run has nothing left once what calls in flight hold is counted."""


@dataclass
class Hold:
    """What one call in flight may still cost, held until it is settled."""

    ledger: "Holds"
    task_id: str
    amount: float
    released: bool = False

    def release(self) -> None:
        self.ledger.release(self)


class Holds:
    """The run budget's reservations, kept in the kernel process (one process serves every
    attempt). A call is held at an estimate of its cost while it is in flight and admitted
    only while what the run has spent plus what the other calls hold is still under its
    budget; the hold is released when the call is settled, after its row is written.
    Calls running together therefore cannot all pass one check once their holds use the
    budget up. A call that turns out dearer than its hold can overshoot, by the excess."""

    def __init__(self) -> None:
        self._held: dict[str, float] = {}
        self._lock = threading.Lock()

    def reserve(
        self, task_id: str, estimate: float, limit: float, spent: Callable[[], float]
    ) -> Hold:
        with self._lock:
            used = spent() + self._held.get(task_id, 0.0)
            if used >= limit - EPSILON:
                raise BudgetExceeded
            self._held[task_id] = self._held.get(task_id, 0.0) + estimate
        return Hold(self, task_id, estimate)

    def release(self, hold: Hold) -> None:
        with self._lock:
            if hold.released:
                return
            hold.released = True
            left = self._held.get(hold.task_id, 0.0) - hold.amount
            if left > EPSILON:
                self._held[hold.task_id] = left
            else:
                self._held.pop(hold.task_id, None)

    def outstanding(self, task_id: str) -> float:
        """What calls still in flight may cost: charged to an attempt that ends before they
        settle, so its figure is never below what the provider may bill."""
        with self._lock:
            return self._held.get(task_id, 0.0)
