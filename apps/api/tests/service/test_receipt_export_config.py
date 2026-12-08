"""Receipt export settings, the startup check and the minute-tick step (ADR-041)."""

import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from cardea.service.database import Fault
from cardea.service.kernel import Kernel
from cardea.service.models import ReceiptExport, ServiceConfig
from cardea.service.runtime import ReceiptExportTick
from cardea.service.server import receipt_export

BASE = {
    "data_dir": "/var/lib/cardea",
    "spiffe_socket": "unix:///run/spire/agent.sock",
    "trust_domain": "example.org",
    "runtime_spiffe_id": "spiffe://example.org/runtime",
}
ENDPOINT = "https://mlflow.example.org/v1/traces"
OTEL = ("opentelemetry.exporter.otlp.proto.http.trace_exporter", "opentelemetry.sdk.trace")


def export(**fields: Any) -> ReceiptExport:
    return ReceiptExport.model_validate({"endpoint": ENDPOINT} | fields)


# Validation


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://mlflow.example.org/v1/traces",
        "http://127.0.0.1:5000/v1/traces",
        "http://[::1]:5000/v1/traces",
        "http://localhost:5000/v1/traces",
    ],
)
def test_https_or_loopback_http_is_accepted(endpoint: str) -> None:
    assert export(endpoint=endpoint).endpoint == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://mlflow.example.org/v1/traces",
        "http://10.0.0.2:5000/v1/traces",
        "http://127.0.0.2:5000/v1/traces",
        "ftp://127.0.0.1/v1/traces",
        "https://user:secret@mlflow.example.org/v1/traces",
        "https://token@mlflow.example.org/v1/traces",
        "https://mlflow.example.org/v1/traces?key=value",
        "https://mlflow.example.org/v1/traces#part",
    ],
)
def test_other_endpoints_are_refused(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        export(endpoint=endpoint)


@pytest.mark.parametrize("name", ["Authorization", "authorization", "AUTHORIZATION"])
def test_an_authorization_header_is_refused_in_any_case(name: str) -> None:
    with pytest.raises(ValidationError, match="authorization_file"):
        export(headers={name: "Bearer value"})
    assert export(headers={"x-mlflow-experiment-id": "1"}).headers == {
        "x-mlflow-experiment-id": "1"
    }


@pytest.mark.parametrize(
    ("field", "accepted", "refused"),
    [
        ("batch", (1, 1000), (0, 1001)),
        ("content_bytes", (256, 16384), (255, 16385)),
        ("timeout_seconds", (0.1, 30), (0, 30.5)),
    ],
)
def test_bounds(field: str, accepted: tuple[float, float], refused: tuple[float, float]) -> None:
    for value in accepted:
        assert getattr(export(**{field: value}), field) == value
    for value in refused:
        with pytest.raises(ValidationError):
            export(**{field: value})


def test_export_is_off_by_default_and_metadata_only() -> None:
    assert ServiceConfig.model_validate(BASE).receipt_export is None
    configured = ServiceConfig.model_validate(
        {**BASE, "receipt_export": {"endpoint": "http://127.0.0.1:5000/v1/traces"}}
    )
    assert configured.receipt_export is not None
    assert configured.receipt_export.include_content is False
    assert configured.receipt_export.mlflow_trace_tags is False


# Startup check


def config_with(tmp_path: Path, **fields: Any) -> ServiceConfig:
    return ServiceConfig.model_validate(
        {**BASE, "data_dir": str(tmp_path), "receipt_export": export(**fields).model_dump()}
    )


def test_startup_turns_export_off_when_otel_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture
) -> None:
    for name in OTEL:
        # A `None` entry makes `import name` raise ImportError, as on a host without it.
        monkeypatch.setitem(sys.modules, name, None)
    with logs.at_level(logging.ERROR, logger="cardea.service.server"):
        assert receipt_export(config_with(tmp_path)) is None
    assert [getattr(r, "code", None) for r in logs.records] == ["receipt_export_unavailable"]


def test_startup_keeps_export_when_otel_is_installed(tmp_path: Path) -> None:
    config = config_with(tmp_path)
    assert receipt_export(config) == config.receipt_export
    assert receipt_export(ServiceConfig.model_validate(BASE)) is None


def test_startup_checks_the_authorization_file_like_other_private_files(tmp_path: Path) -> None:
    secret = tmp_path / "authorization"
    secret.write_text("Bearer value\n")
    secret.chmod(0o644)
    with pytest.raises(Fault) as refused:
        receipt_export(config_with(tmp_path, authorization_file=str(secret)))
    assert refused.value.code == "unsafe_file"
    secret.chmod(0o600)
    assert receipt_export(config_with(tmp_path, authorization_file=str(secret))) is not None
    with pytest.raises(FileNotFoundError):
        receipt_export(config_with(tmp_path, authorization_file=str(tmp_path / "missing")))


# Minute tick


def ticker(config: ReceiptExport | None) -> ReceiptExportTick:
    return ReceiptExportTick(cast(Kernel, SimpleNamespace(receipt_export=config)))


def test_the_tick_step_is_a_no_op_that_imports_nothing_when_export_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "cardea.service.receipt_export", raising=False)
    assert ticker(None).tick() == {}
    assert "cardea.service.receipt_export" not in sys.modules


def fake_exporter(monkeypatch: pytest.MonkeyPatch, tick: Any) -> list[object]:
    """Stands in for the exporter module; records each construction."""
    built: list[object] = []

    class ReceiptExporter:
        def __init__(self, kernel: object, config: ReceiptExport) -> None:
            built.append(self)

        def tick(self) -> dict[str, int]:
            return cast(dict[str, int], tick())

    module = ModuleType("cardea.service.receipt_export")
    module.ReceiptExporter = ReceiptExporter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cardea.service.receipt_export", module)
    return built


def test_the_tick_step_reuses_one_exporter(monkeypatch: pytest.MonkeyPatch) -> None:
    built = fake_exporter(monkeypatch, lambda: {"exported": 2, "skipped": 0})
    tick = ticker(export())
    assert tick.tick() == {"exported": 2, "skipped": 0}
    assert tick.tick() == {"exported": 2, "skipped": 0}
    assert len(built) == 1


def test_a_failing_export_is_logged_by_class_name_only(
    monkeypatch: pytest.MonkeyPatch, logs: pytest.LogCaptureFixture
) -> None:
    def fail() -> dict[str, int]:
        raise ConnectionError("secret receipt content")

    fake_exporter(monkeypatch, fail)
    with logs.at_level(logging.ERROR, logger="cardea.service.runtime"):
        assert ticker(export()).tick() == {}
    (record,) = logs.records
    assert (getattr(record, "code", None), getattr(record, "reason", None)) == (
        "receipt_export_failed",
        "ConnectionError",
    )
    assert record.exc_info is None
    assert "secret" not in logs.text


def test_a_tick_skips_while_the_previous_pass_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    tick = ticker(export())
    inner: list[dict[str, int]] = []

    def slow_pass() -> dict[str, int]:
        # The next minute's tick fires while this pass is still running.
        inner.append(tick.tick())
        return {"exported": 1, "skipped": 0}

    fake_exporter(monkeypatch, slow_pass)
    assert tick.tick() == {"exported": 1, "skipped": 0}
    assert inner == [{"busy": 1}]
    # The lock is released after the pass, so the next tick runs.
    assert tick.tick() == {"exported": 1, "skipped": 0}
