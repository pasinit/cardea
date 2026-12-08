"""Command records as OpenTelemetry spans, beside the receipts (ADR-042, ADR-041).

A workspace session's tool calls are stored as `run_commands` rows (see `commands`). When
receipt export is on, this exporter sends each row as one `execute_tool <tool>` span, one
trace per record, so a judge scores a command like a receipt. It reuses the receipt
exporter's sender and the same discipline:

- it reads committed rows through its own cursor (`command_export_cursor`, the id of the last
  row exported or skipped) and moves it only after a successful export, so a failed export is
  sent again on the next tick (at least once), with the same IDs;
- there is no backfill: the first tick sets the cursor to the table's end and exports nothing;
- `tick()` never raises; problems are logged by class name through `_why`, with the receipt
  exporter's codes (`receipt_export_failed`, `receipt_export_skipped`).

A span carries the run's dimensions (the receipts' own: agent, group, pool, harness, model,
instructions digest, namespace, task), the command's flags, failure, exit code, duration and
output size. The input and an output digest are content: sent only with `include_content`,
each capped at `content_bytes`. A span ends when the kernel stored the record and starts
`duration_ms` before that, so its time is as late as the session's batch.
"""

import hashlib
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from cardea.service.models import now
from cardea.service.receipt_export import (
    _UNREADABLE,
    SERVICE_NAME,
    Attributes,
    ReceiptExporter,
    _capped,
    _nanos,
    _why,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from opentelemetry.sdk.trace import ReadableSpan

log = logging.getLogger(__name__)

SCOPE = "cardea.commands"
_COLUMNS = (
    "id,task_id,attempt,seq,received_at,call_id,tool,input,input_truncated,failed,exit_code,"
    "duration_ms,output_bytes,output_sha256,mcp,flags"
)


def command_span_ids(task_id: str, seq: int) -> tuple[int, int]:
    """Trace and span IDs from the task and the record's sequence, so a resent span keeps
    its identity."""
    digest = hashlib.sha256(f"cardea-command:{task_id}:{seq}".encode()).digest()
    return int.from_bytes(digest[:16]) or 1, int.from_bytes(digest[16:24]) or 1


class CommandExporter(ReceiptExporter):
    """Exports command records. Shares the receipt exporter's configuration and sender."""

    def tick(self) -> dict[str, int]:
        """One export pass. Returns counts, e.g. {"exported": n, "skipped": m} or {"failed": n}.

        Never raises: whatever goes wrong is logged by class name only and retried on the
        next tick.
        """
        try:
            if self._begin():
                return {"exported": 0, "skipped": 0}
            last, spans, skipped = self._read()
        except Exception as error:
            log.warning("command export read failed", extra=_why("receipt_export_failed", error))
            return {"failed": 0}
        if last is None:
            return {"exported": 0, "skipped": 0}
        if spans and not self._send(spans):
            return {"failed": len(spans)}
        try:
            with self.kernel.database.engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT INTO command_export_cursor(id,cursor,updated_at) VALUES (1,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET cursor=MAX(cursor,excluded.cursor),"
                    "updated_at=excluded.updated_at",
                    (last, now().isoformat()),
                )
        except Exception as error:
            # Sent but not recorded: the next tick sends the same spans, with the same IDs.
            log.warning("command export cursor failed", extra=_why("receipt_export_failed", error))
            return {"failed": len(spans)}
        return {"exported": len(spans), "skipped": skipped}

    def _begin(self) -> bool:
        """Start the cursor at the table's end on the first tick; True if it did."""
        with self.kernel.database.read() as conn:
            if conn.exec_driver_sql("SELECT 1 FROM command_export_cursor WHERE id=1").first():
                return False
        with self.kernel.database.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO command_export_cursor(id,cursor,updated_at) "
                "SELECT 1,COALESCE(MAX(id),0),? FROM run_commands WHERE true "
                "ON CONFLICT(id) DO NOTHING",
                (now().isoformat(),),
            )
        return True

    def _read(self) -> tuple[int | None, list["ReadableSpan"], int]:
        """The last row id read, the spans to send and how many rows were skipped."""
        spans: list[ReadableSpan] = []
        skipped, last = 0, None
        contexts: dict[str, Attributes] = {}
        with self.kernel.database.read() as conn:
            cursor = conn.exec_driver_sql(
                "SELECT cursor FROM command_export_cursor WHERE id=1"
            ).scalar_one()
            rows = conn.exec_driver_sql(
                f"SELECT {_COLUMNS} FROM run_commands WHERE id>? ORDER BY id LIMIT ?",
                (int(cursor), self.config.batch),
            ).mappings()
            for row in rows.all():
                last = int(row["id"])
                try:
                    task_id = str(row["task_id"])
                    if task_id not in contexts:
                        contexts[task_id] = self._task_context(conn, task_id)
                    spans.append(self._command_span(row, contexts[task_id]))
                except _UNREADABLE as error:
                    log.warning(
                        "command export skipped", extra=_why("receipt_export_skipped", error)
                    )
                    skipped += 1
        return last, spans, skipped

    def _command_span(self, row: "Mapping[Any, Any]", context: Attributes) -> "ReadableSpan":
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import ReadableSpan
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope
        from opentelemetry.trace import SpanContext, Status, StatusCode, TraceFlags

        task_id, seq, tool = str(row["task_id"]), int(row["seq"]), str(row["tool"])
        failed, exit_code = bool(row["failed"]), row["exit_code"]
        dimensions: dict[str, Any] = {
            "cardea.command.seq": seq,
            "cardea.command.attempt": row["attempt"],
            "cardea.command.flags": row["flags"] or None,
            "cardea.command.failed": failed,
            "cardea.command.exit_code": exit_code,
            "cardea.command.duration_ms": row["duration_ms"],
            "cardea.command.output.bytes": row["output_bytes"],
            "cardea.command.mcp": bool(row["mcp"]),
            # The objective is the receipts' content; a command span carries dimensions only.
            **{key: value for key, value in context.items() if key != "cardea.objective"},
        }
        attributes: Attributes = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool,
            "gen_ai.tool.call.id": str(row["call_id"]) or f"{task_id}:{seq}",
        }
        for key, value in dimensions.items():
            if value is not None:
                attributes[key] = value if isinstance(value, str | int | bool) else str(value)
        # Tags mirror dimensions only: content, added after, is never mirrored.
        if self.config.mlflow_trace_tags:
            attributes |= {
                f"mlflow.traceTag.{key}": str(value)
                for key, value in attributes.items()
                if key.startswith("cardea.")
            }
        if self.config.include_content:
            attributes |= self._command_content(row)
        trace_id, span_id = command_span_ids(task_id, seq)
        ended = datetime.fromisoformat(str(row["received_at"]))
        started = ended - timedelta(milliseconds=int(row["duration_ms"]))
        status = (
            Status(StatusCode.ERROR, "failed" if exit_code is None else f"exit_code_{exit_code}")
            if failed
            else Status(StatusCode.OK)
        )
        return ReadableSpan(
            name=f"execute_tool {tool}",
            context=SpanContext(trace_id, span_id, False, TraceFlags(TraceFlags.SAMPLED)),
            resource=Resource({"service.name": SERVICE_NAME}),
            attributes=attributes,
            status=status,
            start_time=_nanos(started),
            end_time=_nanos(ended),
            instrumentation_scope=InstrumentationScope(SCOPE),
        )

    def _command_content(self, row: "Mapping[Any, Any]") -> Attributes:
        """The input and an output digest, each capped at `content_bytes`. A Cardea tool's
        record has no input: its arguments are on its receipt."""
        limit = self.config.content_bytes
        fields = {"cardea.command.output.sha256": "sha256:" + str(row["output_sha256"])}
        if row["input"]:
            fields["gen_ai.tool.call.arguments"] = str(row["input"])
        content: Attributes = {}
        truncated = bool(row["input_truncated"])
        for key, value in fields.items():
            content[key], cut = _capped(value, limit)
            truncated = truncated or cut
        if truncated:
            content["cardea.content.truncated"] = True
        return content
