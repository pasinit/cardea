"""The harness contract (ADR-033): typed request and result, and the first two adapters."""

import asyncio
import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_confined import WorkerHost, finished

from cardea.hosts import session_worker
from cardea.runtime.agent_session import ClaudeAgentSession, SessionResult
from cardea.runtime.harness import HarnessRequest, HarnessResult
from cardea.service.confined import ConfinedAgentSession, Workers


@pytest.fixture(autouse=True)
def restore_the_cardea_logger() -> Iterator[None]:
    """`session_worker.main()` runs in this process and replaces the `cardea` logger's handler
    and stops it propagating; left so, a later test in the worker cannot capture its records."""
    root = logging.getLogger("cardea")
    handlers, level, propagate = root.handlers[:], root.level, root.propagate
    try:
        yield
    finally:
        root.handlers[:], root.level, root.propagate = handlers, level, propagate


def request(**changes: object) -> HarnessRequest:
    fields: dict[str, object] = {
        "system_prompt": "system",
        "prompt": "do it",
        "mcp_url": "http://127.0.0.1:4100/mcp",
        "mcp_token": "token",
        "tool_names": ("pages-fetch",),
        "max_turns": 4,
        "max_cost_usd": 0.5,
        "timeout_seconds": 30.0,
        "job_key": "task-1:1",
        **changes,
    }
    return HarnessRequest.model_validate(fields)


def test_result_requires_a_reason_exactly_when_it_failed() -> None:
    assert HarnessResult(text="ok", success=True).failure_reason is None
    with pytest.raises(ValidationError):
        HarnessResult(text="", success=False)
    with pytest.raises(ValidationError):
        HarnessResult(text="ok", success=True, failure_reason="timeout")
    failed = HarnessResult.failed("attempt_timeout")
    assert failed.is_error and failed.failure_reason == failed.stop_reason == "attempt_timeout"


def test_legacy_fields_map_onto_the_contract() -> None:
    legacy = SessionResult(text="", is_error=True, stop_reason="error_max_turns")
    assert legacy == HarnessResult.failed("error_max_turns")
    assert HarnessResult.model_validate({"text": "x", "is_error": True}).failure_reason == "error"
    assert SessionResult(text="done", is_error=False, cost_usd=0.1) == HarnessResult(
        text="done", success=True, cost_usd=0.1
    )


def test_request_rejects_unknown_fields_and_nonpositive_bounds() -> None:
    with pytest.raises(ValidationError):
        request(credential="/etc/secret")
    with pytest.raises(ValidationError):
        request(max_turns=0)


def test_claude_harness_takes_the_request_model_over_its_default(tmp_path: Path) -> None:
    adapter = ClaudeAgentSession(model="default-model", api_key="k")
    assert adapter.options(request(), tmp_path)["model"] == "default-model"
    assert adapter.options(request(model="other-model"), tmp_path)["model"] == "other-model"


def test_confined_harness_passes_the_request_model_and_no_credential() -> None:
    host = WorkerHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": 2}})
    session = ConfinedAgentSession(Workers(host), "session", "agent", "default-model")
    result = asyncio.run(session.run(request(model="other-model")))
    assert result == HarnessResult(text="done", success=True, turns=2)
    (started,) = host.starts
    assert started["payload"]["model"] == "other-model"
    assert "model" not in started["payload"]["request"]
    assert "credential" not in json.dumps(started["payload"]).lower()


def test_confined_harness_refuses_malformed_worker_output() -> None:
    host = WorkerHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": "many"}})
    session = ConfinedAgentSession(Workers(host), "session", "agent", None)
    result = asyncio.run(session.run(request()))
    assert result.failure_reason == "worker_output_invalid"


def test_session_worker_speaks_the_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    credential = tmp_path / "credential"
    credential.write_text("key\n")
    monkeypatch.setenv("CARDEA_CREDENTIAL", str(credential))
    monkeypatch.setenv("CARDEA_CREDENTIAL_KIND", "api_key")
    seen: list[tuple[str | None, HarnessRequest]] = []

    async def run(self: ClaudeAgentSession, received: HarnessRequest) -> HarnessResult:
        seen.append((self.model, received))
        return HarnessResult(text="done", success=True, turns=1, cost_usd=0.01)

    monkeypatch.setattr(ClaudeAgentSession, "run", run)
    document = {"model": "m", "request": request().model_dump(mode="json", exclude={"model"})}
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(document).encode())))
    assert session_worker.main() == 0
    output = json.loads(capsys.readouterr().out)["output"]
    assert HarnessResult.model_validate(output) == HarnessResult(
        text="done", success=True, turns=1, cost_usd=0.01
    )
    assert seen == [("m", request(model="m"))]


def test_session_worker_builds_a_keyless_session_for_a_proxied_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ADR-043: with no profile credential and a model URL in the request, the worker runs
    the session through the kernel's proxy; without the URL it still refuses."""
    monkeypatch.delenv("CARDEA_CREDENTIAL", raising=False)
    seen: list[tuple[ClaudeAgentSession, HarnessRequest]] = []

    async def run(self: ClaudeAgentSession, received: HarnessRequest) -> HarnessResult:
        seen.append((self, received))
        return HarnessResult(text="done", success=True, turns=1)

    monkeypatch.setattr(ClaudeAgentSession, "run", run)

    def start(model_url: str | None) -> dict[str, object]:
        document = {
            "model": "m",
            "request": request(model_url=model_url).model_dump(
                mode="json", exclude={"model"}, exclude_none=True
            ),
        }
        monkeypatch.setattr(
            "sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(document).encode()))
        )
        assert session_worker.main() == 0
        output: dict[str, object] = json.loads(capsys.readouterr().out)["output"]
        return output

    proxied = start("http://127.0.11.1:4100")
    assert proxied["success"] is True
    ((adapter, received),) = seen
    assert adapter.api_key is None and adapter.oauth_token is None
    assert received.model_url == "http://127.0.11.1:4100"
    refused = start(None)
    assert refused["failure_reason"] == "harness_credential_missing"


def test_a_session_holds_a_subscription_exactly_when_it_holds_a_token() -> None:
    """ADR-043: a session that holds a subscription token runs in pass-through mode through
    the model proxy; one that holds none gets an API key from the kernel."""
    assert ClaudeAgentSession(model="m", oauth_token="fake-token").subscription
    assert not ClaudeAgentSession(model="m", api_key="fake-key").subscription
    assert not ClaudeAgentSession(model="m", keyless=True).subscription
    host = WorkerHost()
    confined = ConfinedAgentSession(
        Workers(host), "session", "agent", "m", workspace=("workspace", "agent-workspace")
    )
    host.installed["profiles"]["workspace"] = {
        "memory_mb": 3072,
        "network": {"policy": "workspace"},
        "sha256": "p-w",
    }
    host.installed["workers"]["agent-workspace"] = ["workspace"]
    assert not confined.holds_subscription() and not confined.holds_subscription(True)
    # The profile loads a credential (the worker's own token): the session holds it. A run
    # with a workspace is judged by the profile it actually runs under.
    host.installed["profiles"]["session"]["credential"] = True
    assert confined.holds_subscription() and not confined.holds_subscription(True)
    host.installed["profiles"]["workspace"]["credential"] = True
    assert confined.holds_subscription(True)


def test_a_proxied_confined_session_is_sent_the_proxy_url_and_never_a_key() -> None:
    host = WorkerHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": 1}})
    session = ConfinedAgentSession(Workers(host), "session", "agent", "m")
    result = asyncio.run(session.run(request(model_url="http://127.0.11.1:4100")))
    assert result.success
    (started,) = host.starts
    assert started["payload"]["request"]["model_url"] == "http://127.0.11.1:4100"
    # The job document holds the attempt token (the session's bearer) and no model key.
    assert "credential" not in json.dumps(started["payload"]).lower()
    assert "api_key" not in json.dumps(started["payload"]).lower()
    # Without the proxy, the document is what it was before the option existed.
    asyncio.run(ConfinedAgentSession(Workers(host), "session", "agent", "m").run(request()))
    assert "model_url" not in host.starts[1]["payload"]["request"]


def test_session_worker_keeps_the_profiles_subscription_token_for_a_passthrough_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ADR-043: a subscription session's profile still loads its token, which the worker keeps
    as the session's own; without one a pass-through request is refused, never made keyless."""
    token = tmp_path / "credential"
    token.write_text("fake-subscription-token\n")
    seen: list[tuple[ClaudeAgentSession, HarnessRequest]] = []

    async def run(self: ClaudeAgentSession, received: HarnessRequest) -> HarnessResult:
        seen.append((self, received))
        return HarnessResult(text="done", success=True, turns=1)

    monkeypatch.setattr(ClaudeAgentSession, "run", run)
    monkeypatch.setenv("CARDEA_CREDENTIAL_KIND", "oauth_token")

    def start() -> dict[str, object]:
        document = {
            "model": "m",
            "request": request(
                model_url="http://127.0.11.1:4100", model_passthrough=True
            ).model_dump(mode="json", exclude={"model"}, exclude_none=True),
        }
        monkeypatch.setattr(
            "sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(document).encode()))
        )
        assert session_worker.main() == 0
        output: dict[str, object] = json.loads(capsys.readouterr().out)["output"]
        return output

    monkeypatch.setenv("CARDEA_CREDENTIAL", str(token))
    assert start()["success"] is True
    ((adapter, received),) = seen
    assert adapter.oauth_token == "fake-subscription-token" and not adapter.keyless
    assert received.model_passthrough is True
    monkeypatch.delenv("CARDEA_CREDENTIAL")
    assert start()["failure_reason"] == "harness_credential_missing"
