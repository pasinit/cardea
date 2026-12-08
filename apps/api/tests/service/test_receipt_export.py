"""Settled receipts exported as OpenTelemetry spans (ADR-041), through the real kernel path."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode
from test_operations import Auth, FakeClient, Handler, descriptor, policy, submit

from cardea.service import kernel as handlers
from cardea.service import operation_runtime
from cardea.service.auth import Authentication
from cardea.service.database import Database, borrow
from cardea.service.kernel import Kernel, provision
from cardea.service.models import RIGHTS, AgentRunRequest, Principal, ReceiptExport
from cardea.service.operation_runtime import OperationRuntime
from cardea.service.operations import OperationDescriptor, Registry
from cardea.service.receipt_export import ReceiptExporter, span_ids


class Recorder(SpanExporter):
    """Records each exported batch; `fail` makes the next exports fail."""

    def __init__(self) -> None:
        self.batches: list[list[ReadableSpan]] = []
        self.fail: str | None = None

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.batches.append(list(spans))
        if self.fail == "raise":
            raise ConnectionError("https://user:secret@collector.invalid refused")
        if self.fail == "result":
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass

    @property
    def spans(self) -> list[ReadableSpan]:
        return [span for batch in self.batches for span in batch]


@pytest.fixture
def handler() -> Handler:
    return Handler()


@pytest.fixture
def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handler: Handler) -> Iterator[Kernel]:
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(operation_runtime, "LEASE_MARGIN", 0.3)
    monkeypatch.setattr(operation_runtime, "SETTLE_MARGIN", 0.1)
    registry = Registry(
        (OperationDescriptor.model_validate(descriptor(timeout_seconds=1)),),
        {"test.handler": handler},
    )
    db = Database(tmp_path / "data")
    db.migrate()
    principals = tuple(
        Principal(
            principal_id=p,
            kind="service" if p == "runtime" else "human",
            auth_kind="spiffe",
            issuer="test",
            subject=p,
        )
        for p in ("runtime", "supervisor", "outsider")
    ) + (Principal(principal_id="agent", kind="agent", runtime_id="runtime"),)
    provision(db, policy().model_copy(update={"principals": principals}), registry)
    instance = Kernel(db, cast(Authentication, Auth()), operations=registry)
    try:
        yield instance
    finally:
        db.close()


def config(**changes: Any) -> ReceiptExport:
    return ReceiptExport.model_validate({"endpoint": "http://127.0.0.1:5000/v1/traces", **changes})


def enable(kernel: Kernel) -> int:
    """First tick: the cursor starts at the journal's end, with nothing exported."""
    assert ReceiptExporter(kernel, config(), Recorder()).tick() == {"exported": 0, "skipped": 0}
    start = cursor(kernel)
    assert start is not None
    return start


def settle(kernel: Kernel, **changes: Any) -> str:
    task_id = submit(kernel, **changes)
    OperationRuntime(kernel).execute(task_id)
    return task_id


def cursor(kernel: Kernel) -> int | None:
    with kernel.database.read() as conn:
        value = conn.exec_driver_sql("SELECT cursor FROM receipt_export_cursor").scalar()
    return None if value is None else int(value)


def last_event(kernel: Kernel) -> int:
    with kernel.database.read() as conn:
        return int(
            conn.exec_driver_sql(
                "SELECT MAX(cursor) FROM events WHERE namespace='kernel.operations'"
            ).scalar_one()
        )


def attrs(span: ReadableSpan) -> dict[str, Any]:
    return dict(span.attributes or {})


def test_a_succeeded_receipt_is_exported_once_with_stable_ids(kernel: Kernel) -> None:
    enable(kernel)
    task_id = settle(kernel)
    with kernel.database.read() as conn, borrow(conn) as tx:
        receipt = tx.get_operation(task_id, "execute")
    recorder = Recorder()
    exporter = ReceiptExporter(kernel, config(), recorder)
    counts = exporter.tick()
    # Its earlier, non-final transitions are skipped: only the settled revision is sent.
    assert counts["exported"] == 1 and counts["skipped"] >= 1
    [span] = recorder.spans
    digest = hashlib.sha256(b"cardea-receipt:" + receipt.receipt_id.encode()).digest()
    assert span.context is not None
    assert span.context.trace_id == int.from_bytes(digest[:16])
    assert span.context.span_id == int.from_bytes(digest[16:24])
    assert (span.context.trace_id, span.context.span_id) == span_ids(receipt.receipt_id)
    assert span.context.trace_flags.sampled
    assert span.name == "execute_tool mail.send"
    assert span.status.status_code is StatusCode.OK
    assert span.resource.attributes["service.name"] == "cardea-kernel"
    assert span.instrumentation_scope is not None
    assert span.instrumentation_scope.name == "cardea.receipts"
    assert span.start_time is not None and span.end_time is not None
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    assert span.start_time == (receipt.created_at - epoch) // timedelta(microseconds=1) * 1000
    assert span.end_time >= span.start_time
    found = attrs(span)
    assert found["gen_ai.operation.name"] == "execute_tool"
    assert found["gen_ai.tool.name"] == "mail.send"
    assert found["gen_ai.tool.call.id"] == "execute"
    assert found["cardea.receipt.id"] == receipt.receipt_id
    assert found["cardea.receipt.state"] == "succeeded"
    assert found["cardea.operation"] == "mail.send"
    assert found["cardea.operation.effect"] == "effect"
    assert found["cardea.operation.version"] == 1
    assert found["cardea.task.id"] == task_id
    assert found["cardea.namespace"] == "test"
    assert found["cardea.supervisor.id"] == "supervisor"
    assert found["cardea.agent.id"] == "agent"
    assert isinstance(found["cardea.tool.ms"], int)
    assert "cardea.failure.code" not in found
    # Metadata only by default: no arguments, result or objective.
    assert not {"gen_ai.tool.call.arguments", "gen_ai.tool.call.result", "cardea.objective"} & set(
        found
    )
    assert not any(key.startswith("mlflow.") for key in found)
    assert cursor(kernel) == last_event(kernel)
    # Nothing new: the next tick exports nothing and sends nothing.
    assert exporter.tick() == {"exported": 0, "skipped": 0}
    assert len(recorder.batches) == 1


def test_a_failed_receipt_carries_its_failure(kernel: Kernel, handler: Handler) -> None:
    enable(kernel)
    handler.behaviour = "reject"
    settle(kernel)
    recorder = Recorder()
    ReceiptExporter(kernel, config(), recorder).tick()
    [span] = recorder.spans
    found = attrs(span)
    assert found["cardea.receipt.state"] == "failed"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == found["cardea.failure.code"]


def test_content_is_included_only_when_asked_and_capped(kernel: Kernel) -> None:
    enable(kernel)
    body = "é" * 400  # 800 UTF-8 bytes: a cut at an odd byte must not split a character
    settle(kernel, arguments={"to": "user@example.invalid", "body": body})
    recorder = Recorder()
    ReceiptExporter(kernel, config(include_content=True, content_bytes=257), recorder).tick()
    found = attrs(recorder.spans[0])
    arguments = found["gen_ai.tool.call.arguments"]
    assert len(arguments.encode()) <= 257 and arguments.startswith('{"to":"user@example.invalid"')
    assert arguments.encode().decode() == arguments
    assert found["cardea.content.truncated"] is True
    assert json.loads(found["gen_ai.tool.call.result"])["message_id"].startswith("<")
    assert found["cardea.objective"] == "Send the daily recap"


def test_a_failed_export_keeps_the_cursor_and_resends_the_same_span(
    kernel: Kernel, logs: pytest.LogCaptureFixture
) -> None:
    start = enable(kernel)
    settle(kernel)
    recorder = Recorder()
    exporter = ReceiptExporter(kernel, config(), recorder)
    for failure in ("result", "raise"):
        recorder.fail = failure
        assert exporter.tick() == {"failed": 1}
        assert cursor(kernel) == start
    recorder.fail = None
    assert exporter.tick()["exported"] == 1
    first, *_, last = recorder.batches
    assert first[0].context == last[0].context
    assert attrs(first[0]) == attrs(last[0])
    assert cursor(kernel) == last_event(kernel)
    # The repo's log convention, with a class or result name and never the error's text.
    failed = [(r.code, r.reason) for r in logs.records if hasattr(r, "code")]  # type: ignore[attr-defined]
    assert failed == [
        ("receipt_export_failed", "FAILURE"),
        ("receipt_export_failed", "ConnectionError"),
    ]
    assert "secret" not in logs.text


def test_stale_and_unreadable_events_are_skipped(
    kernel: Kernel, logs: pytest.LogCaptureFixture
) -> None:
    enable(kernel)
    task_id = settle(kernel)
    with kernel.database.engine.begin() as conn:
        # An event whose receipt does not exist, and one naming a superseded revision.
        for event_id, operation_id, revision in (("bad", "missing", 0), ("old", "execute", 0)):
            conn.exec_driver_sql(
                "INSERT INTO events(event_id,namespace,event_type,producer_id,task_id,"
                "correlation_id,occurred_at,payload) VALUES (?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    "kernel.operations",
                    "operation.transitioned",
                    "kernel",
                    task_id,
                    operation_id,
                    "2026-12-08T00:00:00+00:00",
                    json.dumps({"revision": revision, "state": "succeeded"}),
                ),
            )
    recorder = Recorder()
    exporter = ReceiptExporter(kernel, config(batch=1), recorder)
    totals = {"exported": 0, "skipped": 0}
    while (counts := exporter.tick()) != {"exported": 0, "skipped": 0}:
        for key in totals:
            totals[key] += counts[key]
    assert totals["exported"] == 1 and totals["skipped"] >= 2
    skips = [(r.code, r.reason) for r in logs.records if hasattr(r, "code")]  # type: ignore[attr-defined]
    assert skips == [("receipt_export_skipped", "StoreError")]
    assert len(recorder.spans) == 1
    assert cursor(kernel) == last_event(kernel)


def test_mlflow_trace_tags_mirror_the_dimensions(kernel: Kernel) -> None:
    enable(kernel)
    settle(kernel)
    recorder = Recorder()
    ReceiptExporter(kernel, config(mlflow_trace_tags=True, include_content=True), recorder).tick()
    found = attrs(recorder.spans[0])
    dimensions = {k: v for k, v in found.items() if k.startswith("cardea.")}
    tags = {k.removeprefix("mlflow.traceTag."): v for k, v in found.items() if "traceTag" in k}
    assert tags["cardea.operation.version"] == "1"
    # Content never becomes a tag, even when it is exported.
    assert "cardea.objective" in dimensions
    assert tags == {k: str(v) for k, v in dimensions.items() if k != "cardea.objective"}
    assert not any("gen_ai" in key for key in tags)


def test_an_unreadable_authorization_file_fails_only_the_export(
    kernel: Kernel, tmp_path: Path
) -> None:
    start = enable(kernel)
    settle(kernel)
    token = tmp_path / "token"
    token.write_text("Bearer secret")
    token.chmod(0o644)  # not private: refused before any request is made
    assert ReceiptExporter(kernel, config(authorization_file=token)).tick() == {"failed": 1}
    assert cursor(kernel) == start


def test_receipts_settled_before_the_first_tick_are_not_exported(kernel: Kernel) -> None:
    settle(kernel, request_id="before")
    recorder = Recorder()
    exporter = ReceiptExporter(kernel, config(), recorder)
    assert exporter.tick() == {"exported": 0, "skipped": 0}
    # The cursor starts at the end of the whole journal, not only of receipt events.
    with kernel.database.read() as conn:
        end = conn.exec_driver_sql("SELECT MAX(cursor) FROM events").scalar_one()
    assert recorder.batches == [] and cursor(kernel) == end >= last_event(kernel)
    after = settle(kernel, request_id="after")
    assert exporter.tick()["exported"] == 1
    [span] = recorder.spans
    assert attrs(span)["cardea.task.id"] == after


def test_agent_run_dimensions_come_from_binding_group_and_run(kernel: Kernel) -> None:
    """An agent run's call carries its harness, model, instructions digest, group, pool
    and run trace. The rows are inserted as an admitted group member's run writes them."""
    task_id = settle(kernel)
    with kernel.database.read() as conn, borrow(conn) as tx:
        receipt = tx.get_operation(task_id, "execute")
    instructions = "Search listings, then email the user one recap."
    request = AgentRunRequest.model_validate(
        {
            "request_id": "routine-0830",
            "agent_id": "agent",
            "namespace": "test",
            "objective": "Daily listings recap",
            "instructions": instructions,
            "operations": ["mail.send"],
            "grants": [*RIGHTS, "models.invoke", "mail.send"],
            "harness": "claude-code",
            "model": "claude-sonnet-5-5",
        }
    )
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    # Raw rows (foreign keys off) stand in for a run admission, which needs a live session.
    with closing(sqlite3.connect(kernel.database.path)) as raw, raw:
        raw.execute(
            "INSERT INTO agent_groups(namespace,name,supervisor_id,generation,"
            "observed_generation,spec_json,spec_sha256,created_at,updated_at) "
            "VALUES ('test','team','supervisor',1,1,'{}','x',?,?)",
            ("2026-12-08T00:00:00+00:00", "2026-12-08T00:00:00+00:00"),
        )
        raw.execute(
            "INSERT INTO group_members(principal_id,namespace,group_name,pool,ordinal,state,"
            "created_at) VALUES ('agent','test','team','dev',0,'active',?)",
            ("2026-12-08T00:00:00+00:00",),
        )
        raw.execute(
            "INSERT INTO task_bindings(task_id,supervisor_id,agent_id,runtime_id,namespace,"
            "request_id,request_digest,request_json,grants_json,admission_cursor) "
            "VALUES ('run-1','supervisor','agent','runtime','test','routine-0830','d',?,'[]',0)",
            (request.model_dump_json(),),
        )
        raw.execute(
            "INSERT INTO agent_runs(task_id,traceparent) VALUES ('run-1',?)", (traceparent,)
        )
    run_receipt = receipt.model_copy(
        update={"request": receipt.request.model_copy(update={"task_id": "run-1"})}
    )
    exporter = ReceiptExporter(kernel, config(mlflow_trace_tags=True), Recorder())
    with kernel.database.read() as conn:
        span = exporter._span(run_receipt, exporter._context(conn, run_receipt))
    found = attrs(span)
    expected = {
        "cardea.task.id": "run-1",
        "cardea.harness": "claude-code",
        "cardea.model": "claude-sonnet-5-5",
        "cardea.instructions.digest": "sha256:" + hashlib.sha256(instructions.encode()).hexdigest(),
        "cardea.group": "team",
        "cardea.pool": "dev",
        "cardea.run.trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    }
    assert {key: found[key] for key in expected} == expected
    assert all(found[f"mlflow.traceTag.{key}"] == value for key, value in expected.items())
    # The digest stands in for the instructions: their text is never exported.
    assert not any(instructions in str(value) for value in found.values())
    assert "cardea.objective" not in found


def test_the_module_imports_without_opentelemetry() -> None:
    probe = (
        "import sys, cardea.service.receipt_export; "
        "print(any(m.startswith('opentelemetry') for m in sys.modules))"
    )
    src = Path(__file__).parents[2] / "src"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(src)},
        timeout=60,
    )
    assert result.stdout.strip() == "False"


def test_span_ids_are_deterministic_and_never_zero() -> None:
    assert span_ids("receipt-1") == span_ids("receipt-1") != span_ids("receipt-2")
    assert all(span_ids("receipt-1"))
