"""Command records exported as OpenTelemetry spans (ADR-042), in the receipt exporter's style."""

import hashlib
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from opentelemetry.trace import StatusCode
from test_operations import Auth, FakeClient, Handler, descriptor, policy, submit
from test_receipt_export import Recorder, attrs

from cardea.service import kernel as handlers
from cardea.service import operation_runtime
from cardea.service.auth import Authentication
from cardea.service.command_export import CommandExporter, command_span_ids
from cardea.service.database import Database
from cardea.service.kernel import Kernel, provision
from cardea.service.models import AgentRunRequest, Principal, ReceiptExport
from cardea.service.operations import OperationDescriptor, Registry
from cardea.service.runtime import CommandExportTick

AT = "2026-12-08T10:00:10+00:00"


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


def add(kernel: Kernel, task_id: str, **fields: Any) -> int:
    """A stored command record, as `commands.store` writes it; returns its sequence."""
    row: dict[str, Any] = {
        "attempt": 1,
        "received_at": AT,
        "call_id": "",
        "tool": "Bash",
        "input": "make test",
        "input_truncated": 0,
        "failed": 0,
        "exit_code": None,
        "duration_ms": 2000,
        "output_bytes": 12,
        "output_sha256": "ab" * 32,
        "mcp": 0,
        "flags": "",
        **fields,
    }
    # Raw, with foreign keys off, so that a run's binding rows need not exist in `tasks`.
    with closing(sqlite3.connect(kernel.database.path)) as raw, raw:
        seq = raw.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM run_commands WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        raw.execute(
            f"INSERT INTO run_commands(task_id,seq,{','.join(row)}) "
            f"VALUES (?,?,{','.join('?' * len(row))})",
            (task_id, seq, *row.values()),
        )
    return int(seq)


def cursor(kernel: Kernel) -> int | None:
    with kernel.database.read() as conn:
        value = conn.exec_driver_sql("SELECT cursor FROM command_export_cursor").scalar()
    return None if value is None else int(value)


def last_id(kernel: Kernel) -> int:
    with kernel.database.read() as conn:
        return int(conn.exec_driver_sql("SELECT MAX(id) FROM run_commands").scalar_one())


def enable(kernel: Kernel) -> None:
    """First tick: the cursor starts at the table's end, with nothing exported."""
    assert CommandExporter(kernel, config(), Recorder()).tick() == {"exported": 0, "skipped": 0}
    assert cursor(kernel) is not None


# Spans


def test_a_command_is_exported_once_as_a_span_with_stable_ids_and_dimensions(
    kernel: Kernel,
) -> None:
    task_id = submit(kernel)
    add(kernel, task_id, call_id="before")
    enable(kernel)
    seq = add(kernel, task_id, call_id="toolu_9", flags="credential-read,push", exit_code=None)
    recorder = Recorder()
    exporter = CommandExporter(kernel, config(), recorder)
    # Records stored before the first tick are never exported: no backfill.
    assert exporter.tick() == {"exported": 1, "skipped": 0}
    [span] = recorder.spans
    digest = hashlib.sha256(f"cardea-command:{task_id}:{seq}".encode()).digest()
    assert span.context is not None
    assert (span.context.trace_id, span.context.span_id) == (
        int.from_bytes(digest[:16]),
        int.from_bytes(digest[16:24]),
    )
    assert (span.context.trace_id, span.context.span_id) == command_span_ids(task_id, seq)
    assert span.context.trace_flags.sampled
    assert span.name == "execute_tool Bash"
    assert span.status.status_code is StatusCode.OK
    assert span.resource.attributes["service.name"] == "cardea-kernel"
    assert span.instrumentation_scope is not None
    assert span.instrumentation_scope.name == "cardea.commands"
    # It ends when the kernel stored it and began `duration_ms` before.
    ended = datetime.fromisoformat(AT)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    assert span.end_time == (ended - epoch) // timedelta(microseconds=1) * 1000
    assert span.start_time == span.end_time - 2_000_000_000
    found = attrs(span)
    assert found["gen_ai.operation.name"] == "execute_tool"
    assert found["gen_ai.tool.name"] == "Bash"
    assert found["gen_ai.tool.call.id"] == "toolu_9"
    assert found["cardea.command.seq"] == seq
    assert found["cardea.command.attempt"] == 1
    assert found["cardea.command.flags"] == "credential-read,push"
    assert found["cardea.command.failed"] is False
    assert found["cardea.command.duration_ms"] == 2000
    assert found["cardea.command.output.bytes"] == 12
    assert found["cardea.command.mcp"] is False
    assert "cardea.command.exit_code" not in found
    assert found["cardea.task.id"] == task_id
    assert found["cardea.namespace"] == "test"
    assert found["cardea.supervisor.id"] == "supervisor"
    assert found["cardea.agent.id"] == "agent"
    # Metadata only by default: neither the command nor a digest of what it printed.
    assert not {"gen_ai.tool.call.arguments", "cardea.command.output.sha256"} & set(found)
    assert not any(key.startswith("mlflow.") for key in found)
    assert cursor(kernel) == last_id(kernel)
    # Nothing new: the next tick sends nothing.
    assert exporter.tick() == {"exported": 0, "skipped": 0}
    assert len(recorder.batches) == 1


def test_a_failed_command_carries_its_exit_code_and_no_flags_attribute_when_unflagged(
    kernel: Kernel,
) -> None:
    task_id = submit(kernel)
    enable(kernel)
    add(kernel, task_id, failed=1, exit_code=2)
    add(kernel, task_id, failed=1)
    add(kernel, task_id, tool="mcp__cardea__env-try", input="", mcp=1)
    recorder = Recorder()
    CommandExporter(kernel, config(), recorder).tick()
    first, second, third = recorder.spans
    assert first.status.status_code is StatusCode.ERROR
    assert first.status.description == "exit_code_2"
    assert attrs(first)["cardea.command.failed"] is True
    assert attrs(first)["cardea.command.exit_code"] == 2
    assert second.status.status_code is StatusCode.ERROR and second.status.description == "failed"
    assert "cardea.command.exit_code" not in attrs(second)
    assert "cardea.command.flags" not in attrs(first)
    # Without a harness call id, the span is named by its task and sequence.
    assert attrs(first)["gen_ai.tool.call.id"] == f"{task_id}:1"
    assert third.name == "execute_tool mcp__cardea__env-try"
    assert attrs(third)["cardea.command.mcp"] is True and "gen_ai.tool.call.arguments" not in attrs(
        third
    )


def test_content_is_included_only_when_asked_and_capped(kernel: Kernel) -> None:
    task_id = submit(kernel)
    enable(kernel)
    # 800 UTF-8 bytes: a cut at an odd byte must not split a character.
    add(kernel, task_id, input="é" * 400)
    add(kernel, task_id, input="short", output_sha256="cd" * 32)
    recorder = Recorder()
    CommandExporter(kernel, config(include_content=True, content_bytes=257), recorder).tick()
    long, short = (attrs(span) for span in recorder.spans)
    arguments = long["gen_ai.tool.call.arguments"]
    assert len(arguments.encode()) <= 257 and arguments.encode().decode() == arguments
    assert arguments == "é" * 128
    assert long["cardea.content.truncated"] is True
    assert long["cardea.command.output.sha256"] == "sha256:" + "ab" * 32
    assert short["gen_ai.tool.call.arguments"] == "short"
    assert short["cardea.command.output.sha256"] == "sha256:" + "cd" * 32
    assert "cardea.content.truncated" not in short
    # The objective is the receipts' content, not a command's.
    assert "cardea.objective" not in long


def test_a_record_the_session_cut_is_marked_truncated_even_under_the_cap(kernel: Kernel) -> None:
    task_id = submit(kernel)
    enable(kernel)
    add(kernel, task_id, input="x" * 2048, input_truncated=1)
    recorder = Recorder()
    CommandExporter(kernel, config(include_content=True, content_bytes=16384), recorder).tick()
    found = attrs(recorder.spans[0])
    assert len(found["gen_ai.tool.call.arguments"]) == 2048
    assert found["cardea.content.truncated"] is True


def test_mlflow_trace_tags_mirror_the_dimensions_and_never_the_content(kernel: Kernel) -> None:
    task_id = submit(kernel)
    enable(kernel)
    add(kernel, task_id, flags="push", failed=1, exit_code=1)
    recorder = Recorder()
    CommandExporter(kernel, config(mlflow_trace_tags=True, include_content=True), recorder).tick()
    found = attrs(recorder.spans[0])
    dimensions = {k: v for k, v in found.items() if k.startswith("cardea.")}
    tags = {k.removeprefix("mlflow.traceTag."): v for k, v in found.items() if "traceTag" in k}
    assert tags["cardea.command.flags"] == "push" and tags["cardea.command.failed"] == "True"
    assert tags["cardea.command.exit_code"] == "1"
    # The digest is content: exported as an attribute, never a tag.
    assert "cardea.command.output.sha256" in dimensions
    assert tags == {k: str(v) for k, v in dimensions.items() if k != "cardea.command.output.sha256"}
    assert not any("gen_ai" in key for key in tags)


def test_agent_run_dimensions_come_from_binding_group_and_run(kernel: Kernel) -> None:
    """The same dimensions as the receipts of that task: harness, model, instructions digest,
    group, pool, run trace. The rows are inserted as an admitted group member's run writes."""
    enable(kernel)
    instructions = "Search listings, then email the user one recap."
    request = AgentRunRequest.model_validate(
        {
            "request_id": "routine-0830",
            "agent_id": "agent",
            "namespace": "test",
            "objective": "Daily listings recap",
            "instructions": instructions,
            "operations": ["mail.send"],
            "grants": ["models.invoke", "mail.send", "objects.read", "objects.write"],
            "harness": "claude-code",
            "model": "claude-sonnet-5-5",
        }
    )
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    with closing(sqlite3.connect(kernel.database.path)) as raw, raw:
        raw.execute(
            "INSERT INTO agent_groups(namespace,name,supervisor_id,generation,"
            "observed_generation,spec_json,spec_sha256,created_at,updated_at) "
            "VALUES ('test','team','supervisor',1,1,'{}','x',?,?)",
            (AT, AT),
        )
        raw.execute(
            "INSERT INTO group_members(principal_id,namespace,group_name,pool,ordinal,state,"
            "created_at) VALUES ('agent','test','team','dev',0,'active',?)",
            (AT,),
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
    add(kernel, "run-1")
    add(kernel, "run-1")
    recorder = Recorder()
    CommandExporter(kernel, config(mlflow_trace_tags=True, include_content=True), recorder).tick()
    first, second = (attrs(span) for span in recorder.spans)
    expected = {
        "cardea.task.id": "run-1",
        "cardea.namespace": "test",
        "cardea.agent.id": "agent",
        "cardea.harness": "claude-code",
        "cardea.model": "claude-sonnet-5-5",
        "cardea.instructions.digest": "sha256:" + hashlib.sha256(instructions.encode()).hexdigest(),
        "cardea.group": "team",
        "cardea.pool": "dev",
        "cardea.run.trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    }
    for found in (first, second):
        assert {key: found[key] for key in expected} == expected
        assert all(found[f"mlflow.traceTag.{key}"] == value for key, value in expected.items())
        assert not any(instructions in str(value) for value in found.values())
    # One trace per command: each has its own IDs.
    assert recorder.spans[0].context != recorder.spans[1].context
    assert first["cardea.command.seq"] == 1 and second["cardea.command.seq"] == 2


# The cursor


def test_commands_stored_before_the_first_tick_are_not_exported(kernel: Kernel) -> None:
    task_id = submit(kernel)
    add(kernel, task_id)
    recorder = Recorder()
    exporter = CommandExporter(kernel, config(), recorder)
    assert exporter.tick() == {"exported": 0, "skipped": 0}
    assert recorder.batches == [] and cursor(kernel) == last_id(kernel)
    add(kernel, task_id)
    assert exporter.tick() == {"exported": 1, "skipped": 0}
    assert attrs(recorder.spans[0])["cardea.command.seq"] == 2


def test_a_failed_export_keeps_the_cursor_and_resends_the_same_span(
    kernel: Kernel, logs: pytest.LogCaptureFixture
) -> None:
    task_id = submit(kernel)
    enable(kernel)
    start = cursor(kernel)
    add(kernel, task_id, input="secret command text")
    recorder = Recorder()
    exporter = CommandExporter(kernel, config(), recorder)
    for failure in ("result", "raise"):
        recorder.fail = failure
        assert exporter.tick() == {"failed": 1}
        assert cursor(kernel) == start
    recorder.fail = None
    assert exporter.tick()["exported"] == 1
    first, *_, last = recorder.batches
    assert first[0].context == last[0].context and attrs(first[0]) == attrs(last[0])
    assert cursor(kernel) == last_id(kernel)
    failed = [(r.code, r.reason) for r in logs.records if hasattr(r, "code")]  # type: ignore[attr-defined]
    assert failed == [
        ("receipt_export_failed", "FAILURE"),
        ("receipt_export_failed", "ConnectionError"),
    ]
    assert "secret" not in logs.text


def test_the_commands_cursor_is_not_the_receipts(kernel: Kernel) -> None:
    from test_receipt_export import cursor as receipt_cursor

    from cardea.service.receipt_export import ReceiptExporter

    task_id = submit(kernel)
    assert ReceiptExporter(kernel, config(), Recorder()).tick() == {"exported": 0, "skipped": 0}
    # The receipt exporter's first tick did not start the commands' cursor.
    assert receipt_cursor(kernel) is not None and cursor(kernel) is None
    add(kernel, task_id)
    enable(kernel)
    recorder = Recorder()
    assert ReceiptExporter(kernel, config(), recorder).tick()["exported"] == 0
    assert recorder.spans == []


def test_rows_are_exported_in_order_across_ticks_of_a_small_batch(kernel: Kernel) -> None:
    task_id = submit(kernel)
    enable(kernel)
    for _ in range(5):
        add(kernel, task_id)
    recorder = Recorder()
    exporter = CommandExporter(kernel, config(batch=2), recorder)
    sent = [exporter.tick()["exported"] for _ in range(4)]
    assert sent == [2, 2, 1, 0]
    assert [attrs(s)["cardea.command.seq"] for s in recorder.spans] == [1, 2, 3, 4, 5]


def test_an_unreadable_record_is_skipped_and_the_cursor_moves_on(
    kernel: Kernel, logs: pytest.LogCaptureFixture
) -> None:
    task_id = submit(kernel)
    enable(kernel)
    add(kernel, task_id, received_at="not a time")
    add(kernel, task_id)
    recorder = Recorder()
    assert CommandExporter(kernel, config(), recorder).tick() == {"exported": 1, "skipped": 1}
    assert [attrs(s)["cardea.command.seq"] for s in recorder.spans] == [2]
    skips = [(r.code, r.reason) for r in logs.records if hasattr(r, "code")]  # type: ignore[attr-defined]
    assert skips == [("receipt_export_skipped", "ValueError")]
    assert cursor(kernel) == last_id(kernel)


def test_tick_never_raises(kernel: Kernel, logs: pytest.LogCaptureFixture) -> None:
    task_id = submit(kernel)
    enable(kernel)
    add(kernel, task_id)
    exporter = CommandExporter(kernel, config(), Recorder())

    def broken() -> Any:
        raise RuntimeError("secret table name")

    exporter._read = broken  # type: ignore[method-assign]
    assert exporter.tick() == {"failed": 0}
    assert [(r.code, r.reason) for r in logs.records if hasattr(r, "code")] == [  # type: ignore[attr-defined]
        ("receipt_export_failed", "RuntimeError")
    ]
    assert "secret" not in logs.text


def test_span_ids_are_deterministic_and_never_zero() -> None:
    assert command_span_ids("task-a", 1) == command_span_ids("task-a", 1)
    assert command_span_ids("task-a", 1) != command_span_ids("task-a", 2)
    assert command_span_ids("task-a", 1) != command_span_ids("task-b", 1)
    assert all(command_span_ids("task-a", 1))


def test_the_module_imports_without_opentelemetry() -> None:
    probe = (
        "import sys, cardea.service.command_export; "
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


# The minute tick


def ticker(config: ReceiptExport | None) -> CommandExportTick:
    return CommandExportTick(cast(Kernel, SimpleNamespace(receipt_export=config)))


def fake_exporter(monkeypatch: pytest.MonkeyPatch, tick: Any) -> list[object]:
    built: list[object] = []

    class Exporter:
        def __init__(self, kernel: object, config: ReceiptExport) -> None:
            built.append(self)

        def tick(self) -> dict[str, int]:
            return cast(dict[str, int], tick())

    module = ModuleType("cardea.service.command_export")
    module.CommandExporter = Exporter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cardea.service.command_export", module)
    return built


def test_the_command_tick_is_a_no_op_that_imports_nothing_when_export_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "cardea.service.command_export", raising=False)
    assert ticker(None).tick() == {}
    assert "cardea.service.command_export" not in sys.modules


def test_the_command_tick_reuses_one_exporter_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture
) -> None:
    built = fake_exporter(monkeypatch, lambda: {"exported": 2, "skipped": 0})
    tick = ticker(config())
    assert tick.tick() == tick.tick() == {"exported": 2, "skipped": 0}
    assert len(built) == 1

    def fail() -> dict[str, int]:
        raise ConnectionError("secret command text")

    fake_exporter(monkeypatch, fail)
    assert ticker(config()).tick() == {}
    (record,) = (r for r in logs.records if hasattr(r, "code"))
    assert (record.code, record.reason) == ("receipt_export_failed", "ConnectionError")  # type: ignore[attr-defined]
    assert "secret" not in logs.text
