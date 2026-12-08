"""Settled receipts as OpenTelemetry spans, for non-blocking judges (ADR-041).

The kernel appends a `kernel.operations` event in the same transaction as every receipt
change. The exporter reads those events after they commit, through its own cursor, and
sends one `execute_tool` span per settled receipt over OTLP/HTTP, so a judge such as
self-hosted MLflow can score calls asynchronously.

It is diagnostic only: it reads committed state and writes nothing but its cursor, so an
export can never block, fail or change an operation. A failed export leaves the cursor
where it was and the next tick sends the same spans again (at least once). Span IDs are
derived from the receipt ID, so a resend carries the same IDs and a receiver can dedupe.

There is no backfill. The journal is never deleted, so on a long-running host a first
enable would otherwise replay all of it, and judges only score recent traces anyway. The
first tick sets the cursor to the journal's end and exports nothing; later ticks export
what commits after it.

OpenTelemetry is imported lazily: a host without it imports this module fine and only
fails when export is configured.
"""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from cardea.kernel.models import OperationReceipt, OperationState
from cardea.kernel.store import StoreError
from cardea.service import tracing
from cardea.service.database import Fault, borrow, private_file
from cardea.service.models import ReceiptExport, now

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExporter

    from cardea.service.kernel import Kernel

log = logging.getLogger(__name__)

SETTLED = frozenset({OperationState.SUCCEEDED, OperationState.FAILED, OperationState.CANCELLED})
SERVICE_NAME = "cardea-kernel"
SCOPE = "cardea.receipts"
# Fields that carry call content; never mirrored as MLflow trace tags.
CONTENT = frozenset({"cardea.objective", "cardea.content.truncated"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# A malformed receipt, binding or request is skipped rather than wedging the cursor.
_UNREADABLE = (StoreError, Fault, ValueError, KeyError, TypeError)

Attributes = dict[str, str | int | bool]


def span_ids(receipt_id: str) -> tuple[int, int]:
    """Trace and span IDs from the receipt ID, so a resent span keeps its identity."""
    digest = hashlib.sha256(b"cardea-receipt:" + receipt_id.encode()).digest()
    # An all-zero ID is invalid in W3C trace context; vanishingly unlikely, but fixed.
    trace_id = int.from_bytes(digest[:16]) or 1
    span_id = int.from_bytes(digest[16:24]) or 1
    return trace_id, span_id


def _nanos(at: datetime) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1) * 1000


def _capped(text: str, limit: int) -> tuple[str, bool]:
    """UTF-8 text of at most `limit` bytes, cut on a character boundary."""
    encoded = text.encode()
    if len(encoded) <= limit:
        return text, False
    return encoded[:limit].decode(errors="ignore"), True


def _why(code: str, cause: BaseException | str) -> dict[str, str]:
    """Log fields: a class or result name only, never exception text (URLs, tokens)."""
    return {"code": code, "reason": cause if isinstance(cause, str) else type(cause).__name__}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ReceiptExporter:
    def __init__(
        self, kernel: "Kernel", config: ReceiptExport, exporter: "SpanExporter | None" = None
    ) -> None:
        self.kernel, self.config, self.exporter = kernel, config, exporter

    def tick(self) -> dict[str, int]:
        """One export pass. Returns counts, e.g. {"exported": n, "skipped": m} or {"failed": n}.

        Never raises: whatever goes wrong is logged by class name only (an exception's
        text could hold a URL or a token) and retried on the next tick.
        """
        try:
            if self._start():
                return {"exported": 0, "skipped": 0}
            last, spans, skipped = self._collect()
        except Exception as error:
            log.warning("receipt export read failed", extra=_why("receipt_export_failed", error))
            return {"failed": 0}
        if last is None:
            return {"exported": 0, "skipped": 0}
        if spans and not self._send(spans):
            return {"failed": len(spans)}
        try:
            with self.kernel.database.engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO receipt_export_cursor(id,cursor,updated_at) VALUES (1,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET cursor=MAX(cursor,excluded.cursor),"
                    "updated_at=excluded.updated_at",
                    (last, now().isoformat()),
                )
        except Exception as error:
            # Sent but not recorded: the next tick sends the same spans, with the same IDs.
            log.warning("receipt export cursor failed", extra=_why("receipt_export_failed", error))
            return {"failed": len(spans)}
        return {"exported": len(spans), "skipped": skipped}

    def _start(self) -> bool:
        """Start the cursor at the journal's end on the first tick; True if it did."""
        with self.kernel.database.read() as conn:
            if conn.exec_driver_sql("SELECT 1 FROM receipt_export_cursor WHERE id=1").first():
                return False
        with self.kernel.database.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO receipt_export_cursor(id,cursor,updated_at) "
                "SELECT 1,COALESCE(MAX(cursor),0),? FROM events WHERE true "
                "ON CONFLICT(id) DO NOTHING",
                (now().isoformat(),),
            )
        return True

    def _collect(self) -> tuple[int | None, list["ReadableSpan"], int]:
        """The last event cursor read, the spans to send and how many events were skipped."""
        spans: list[ReadableSpan] = []
        skipped, last = 0, None
        with self.kernel.database.read() as conn, borrow(conn) as tx:
            cursor = conn.exec_driver_sql(
                "SELECT cursor FROM receipt_export_cursor WHERE id=1"
            ).scalar_one()
            rows = conn.exec_driver_sql(
                "SELECT cursor,task_id,correlation_id,payload FROM events "
                "WHERE namespace='kernel.operations' AND cursor>? ORDER BY cursor LIMIT ?",
                (int(cursor), self.config.batch),
            ).mappings()
            for row in rows.all():
                last = int(row["cursor"])
                try:
                    payload = json.loads(row["payload"])
                    receipt = tx.get_operation(str(row["task_id"]), str(row["correlation_id"]))
                    if receipt.state not in SETTLED or payload["revision"] != receipt.revision:
                        # Not final yet, or superseded: a later event carries the final one.
                        skipped += 1
                        continue
                    spans.append(self._span(receipt, self._context(conn, receipt)))
                except _UNREADABLE as error:
                    log.warning(
                        "receipt export skipped", extra=_why("receipt_export_skipped", error)
                    )
                    skipped += 1
        return last, spans, skipped

    def _send(self, spans: list["ReadableSpan"]) -> bool:
        from opentelemetry.sdk.trace.export import SpanExportResult

        exporter = self.exporter
        try:
            if exporter is None:
                exporter = self._otlp()
            try:
                result = exporter.export(spans)
            finally:
                if self.exporter is None:
                    exporter.shutdown()
        except Exception as error:
            log.warning("receipt export failed", extra=_why("receipt_export_failed", error))
            return False
        if result is not SpanExportResult.SUCCESS:
            log.warning("receipt export failed", extra=_why("receipt_export_failed", result.name))
            return False
        return True

    def _otlp(self) -> "SpanExporter":
        """A fresh exporter per pass, so a rotated token file is picked up."""
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        headers = dict(self.config.headers)
        if self.config.authorization_file is not None:
            token = private_file(self.config.authorization_file).decode().strip()
            headers["Authorization"] = token
        return OTLPSpanExporter(
            endpoint=self.config.endpoint,
            headers=headers,
            timeout=self.config.timeout_seconds,
        )

    def _context(self, conn: sa.Connection, receipt: OperationReceipt) -> Attributes:
        return self._task_context(conn, receipt.request.task_id)

    def _task_context(self, conn: sa.Connection, task_id: str) -> Attributes:
        """`cardea.*` dimensions from the task's binding, group and agent run."""
        found: dict[str, Any] = {"cardea.task.id": task_id}
        binding = (
            conn.exec_driver_sql(
                "SELECT supervisor_id,agent_id,namespace,request_json FROM task_bindings "
                "WHERE task_id=?",
                (task_id,),
            )
            .mappings()
            .first()
        )
        if binding is not None:
            request = json.loads(binding["request_json"])
            if not isinstance(request, dict):
                raise TypeError("task request is not an object")
            instructions = request.get("instructions")
            found |= {
                "cardea.namespace": binding["namespace"],
                "cardea.supervisor.id": binding["supervisor_id"],
                "cardea.agent.id": binding["agent_id"],
                "cardea.harness": request.get("harness"),
                "cardea.model": request.get("model"),
                "cardea.instructions.digest": (
                    "sha256:" + hashlib.sha256(instructions.encode()).hexdigest()
                    if isinstance(instructions, str)
                    else None
                ),
            }
            if self.config.include_content and isinstance(request.get("objective"), str):
                found["cardea.objective"] = request["objective"]
            member = conn.exec_driver_sql(
                "SELECT group_name,pool FROM group_members WHERE principal_id=?",
                (binding["agent_id"],),
            ).first()
            if member is not None:
                found |= {"cardea.group": member[0], "cardea.pool": member[1]}
        traceparent = conn.exec_driver_sql(
            "SELECT traceparent FROM agent_runs WHERE task_id=?", (task_id,)
        ).scalar()
        run = tracing.parse(traceparent) if isinstance(traceparent, str) else None
        found["cardea.run.trace_id"] = run.trace_id if run is not None else None
        return {key: value for key, value in found.items() if value is not None}

    def _span(self, receipt: OperationReceipt, context: Attributes) -> "ReadableSpan":
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import ReadableSpan
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope
        from opentelemetry.trace import SpanContext, Status, StatusCode, TraceFlags

        name, failure = receipt.request.name, receipt.failure
        # The version the call ran under is recorded on its receipt; the registry's is a
        # fallback, and the effect class comes from the installed descriptor.
        stored, effect, version = receipt.request.arguments, None, None
        if name in self.kernel.operations:
            binding = self.kernel.operations.get(name).cardea
            effect, version = binding.effect, binding.version
        recorded = stored.get("operation_version")
        if isinstance(recorded, int) and not isinstance(recorded, bool):
            version = recorded
        dimensions: dict[str, Any] = {
            "cardea.receipt.id": receipt.receipt_id,
            "cardea.receipt.state": receipt.state.value,
            "cardea.failure.code": failure.code if failure else None,
            "cardea.failure.reason": failure.details.get("reason") if failure else None,
            "cardea.operation": name,
            "cardea.operation.effect": effect,
            "cardea.operation.version": version,
            "cardea.tool.ms": receipt.usage.tool_milliseconds,
            "cardea.output.bytes": receipt.usage.output_bytes,
            **context,
        }
        attributes: Attributes = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.id": receipt.request.operation_id,
        }
        for key, value in dimensions.items():
            if isinstance(value, str | int | bool):
                attributes[key] = value
            elif value is not None:
                attributes[key] = _json(value)
        if self.config.include_content:
            attributes |= self._content(receipt, attributes.pop("cardea.objective", None))
        if self.config.mlflow_trace_tags:
            attributes |= {
                f"mlflow.traceTag.{key}": str(value)
                for key, value in attributes.items()
                if key.startswith("cardea.") and key not in CONTENT
            }
        trace_id, span_id = span_ids(receipt.receipt_id)
        status = (
            Status(StatusCode.OK)
            if receipt.state is OperationState.SUCCEEDED
            else Status(StatusCode.ERROR, failure.code if failure else receipt.state.value)
        )
        return ReadableSpan(
            name=f"execute_tool {name}",
            context=SpanContext(trace_id, span_id, False, TraceFlags(TraceFlags.SAMPLED)),
            resource=Resource({"service.name": SERVICE_NAME}),
            attributes=attributes,
            status=status,
            start_time=_nanos(receipt.created_at),
            end_time=_nanos(receipt.updated_at),
            instrumentation_scope=InstrumentationScope(SCOPE),
        )

    def _content(self, receipt: OperationReceipt, objective: object) -> Attributes:
        """Arguments, result and objective, each capped at `content_bytes`.

        The receipt's arguments are as stored, so a call the content gate refused carries
        its redacted form, never the refused text.
        """
        limit = self.config.content_bytes
        # The kernel stores the call's arguments under `arguments`, beside its own
        # provenance (descriptor digest, scope key, policy revision); only the call's go.
        stored = receipt.request.arguments
        arguments = stored["arguments"] if isinstance(stored.get("arguments"), dict) else stored
        fields = {"gen_ai.tool.call.arguments": _json(arguments)}
        if receipt.result is not None and "output" in receipt.result:
            fields["gen_ai.tool.call.result"] = _json(receipt.result["output"])
        if isinstance(objective, str):
            fields["cardea.objective"] = objective
        content: Attributes = {}
        truncated = False
        for key, value in fields.items():
            content[key], cut = _capped(value, limit)
            truncated = truncated or cut
        if truncated:
            content["cardea.content.truncated"] = True
        return content
