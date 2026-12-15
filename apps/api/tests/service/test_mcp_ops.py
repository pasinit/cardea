"""Bring-your-own MCP servers (ADR-047 slice a): `mcp.call` against a fixture server."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cardea_mcp_ops import Mcp
from cardea_mcp_ops.config import McpConfig

from cardea.service.operations import OperationContext, OperationRejected

SERVER = str(Path(__file__).with_name("mcp_fixture_server.py"))
SECRET = "tok_TEST" + "q7Xz" * 6


BOUND = "bound_TEST" + "k3Wm" * 6


def reader(bindings: dict[str, str] | None = None) -> Any:
    table = {"ledger-token": BOUND} if bindings is None else bindings
    return table.get


def context(role: str = "eng.dev", bindings: dict[str, str] | None = None) -> OperationContext:
    group, pool = role.split(".")
    return OperationContext(
        task_id="t",
        namespace="eng",
        receipt_id="r",
        deadline=datetime.now(UTC) + timedelta(seconds=60),
        effect_key="k",
        group=group,
        pool=pool,
        read_tool_credential=reader(bindings),
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def config(**changes: Any) -> McpConfig:
    server = {
        "transport": "stdio",
        "command": [sys.executable, SERVER],
        "tools": ["add_entry", "environment", "big", "credential_check"],
        "roles": ["eng.dev"],
        "credential": "ledger-token",
        **changes,
    }
    return McpConfig.model_validate({"servers": {"ledger": server}})


def args(tool: str, **arguments: Any) -> dict[str, Any]:
    return {"server": "ledger", "tool": tool, "arguments": arguments, "client_key": "c1"}


def test_a_stdio_server_registered_by_config_answers() -> None:
    out = run(Mcp(config()).call(args("add_entry", account="a", cents=5), context()))
    assert out["is_error"] is False and out["server"] == "ledger"
    assert out["structured"] == {"account": "a", "cents": 5, "ok": True}


def test_a_role_without_the_server_is_refused() -> None:
    with pytest.raises(OperationRejected) as refused:
        run(Mcp(config()).call(args("add_entry", account="a", cents=5), context("eng.product")))
    assert refused.value.code == "server_not_allowed"


def test_an_unlisted_tool_and_server_are_refused() -> None:
    with pytest.raises(OperationRejected) as refused:
        run(Mcp(config()).call(args("delete_all"), context()))
    assert refused.value.code == "tool_not_allowed"
    with pytest.raises(OperationRejected) as refused:
        run(Mcp(config()).call({**args("add_entry"), "server": "other"}, context()))
    assert refused.value.code == "server_not_allowed"


def test_the_server_sees_a_clean_environment_and_no_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FIXTURE_SECRET", SECRET)
    monkeypatch.setenv("CARDEA_TOKEN", SECRET)
    out = run(Mcp(config()).call(args("environment"), context()))
    assert SECRET not in json.dumps(out)
    assert out["structured"]["secret"] == ""
    assert "CARDEA_TOKEN" not in out["structured"]["env"]
    assert "cardea-mcp-" in out["structured"]["cwd"]


def test_a_bound_credential_is_injected_and_never_returned() -> None:
    out = run(Mcp(config()).call(args("credential_check"), context()))
    assert out["structured"]["present"] is True and out["structured"]["length"] == len(BOUND)
    assert BOUND not in json.dumps(out) and "[redacted]" in json.dumps(out)


def test_a_server_without_a_bound_credential_is_refused() -> None:
    with pytest.raises(OperationRejected) as refused:
        run(Mcp(config()).call(args("credential_check"), context(bindings={})))
    assert refused.value.code == "credential_unavailable"
    # No binding for the caller means the call never reached the server.
    assert BOUND not in str(refused.value)


def test_a_server_naming_no_credential_gets_none() -> None:
    out = run(Mcp(config(credential=None)).call(args("credential_check"), context()))
    assert out["structured"]["present"] is False


def test_the_secret_is_not_in_an_error() -> None:
    mcp = Mcp(config(tools=["nope"], command=[sys.executable, "-c", "import sys;sys.exit(3)"]))
    with pytest.raises(RuntimeError) as failed:
        run(mcp.call(args("nope"), context()))
    assert BOUND not in str(failed.value)


def test_output_is_bounded() -> None:
    out = run(Mcp(config(max_output_bytes=1024)).call(args("big"), context()))
    assert out["truncated"] is True and len(str(out["text"]).encode()) <= 1024


def test_the_host_file_has_no_place_for_a_secret() -> None:
    for extra in ({"env": {"A": "b"}}, {"headers": {"Authorization": "x"}}):
        with pytest.raises(ValueError):
            config(**extra)
    with pytest.raises(ValueError):
        config(transport="http", command=None, url="http://tickets.example.invalid/mcp")
    with pytest.raises(ValueError):
        config(transport="http", command=None, url="https://u:p@tickets.example.invalid/mcp")
    with pytest.raises(ValueError):
        config(command=["relative/server"])


@pytest.fixture
def http_server() -> Iterator[int]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, SERVER, "http", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k != "FIXTURE_SECRET"},
    )
    try:
        for _ in range(100):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        yield port
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.loopback
def test_an_http_server_is_reached_at_its_declared_url_only(http_server: int) -> None:
    mcp = Mcp(config(transport="http", command=None, url=f"http://127.0.0.1:{http_server}/mcp"))
    out = run(mcp.call(args("add_entry", account="b", cents=7), context()))
    assert out["structured"] == {"account": "b", "cents": 7, "ok": True}
    dead = Mcp(config(transport="http", command=None, url="http://127.0.0.1:9/mcp"))
    with pytest.raises(RuntimeError) as failed:
        run(dead.call(args("add_entry", account="b", cents=7), context()))
    assert "127.0.0.1" not in str(failed.value)


# Through the kernel: the real grant check, the receipt and the logs.

import test_email_ops as base  # noqa: E402
from cardea_mcp_ops import descriptors, handlers  # noqa: E402
from test_agent_runs import FakeSession, call  # noqa: E402

from cardea.runtime.agent_session import SessionResult  # noqa: E402
from cardea.service.agent_run_runtime import AgentRunRuntime  # noqa: E402
from cardea.service.credentials import Credentials  # noqa: E402
from cardea.service.kernel import Kernel  # noqa: E402
from cardea.service.models import RIGHTS, AgentRunRequest, CredentialsConfig  # noqa: E402

MCP_GRANTS = (*RIGHTS, "models.invoke", "mcp.call", "mailbox.inbox")
SESSION = FakeSession()
BASE_POOL = base.pool


def pool_for(name: str) -> dict[str, Any]:
    pool = BASE_POOL(name)
    # Only `dev` holds the grant and is offered the operation.
    pool["grants"] = list(
        MCP_GRANTS if name == "dev" else (*RIGHTS, "models.invoke", "mailbox.inbox")
    )
    pool["run"] = {
        **pool["run"],
        "operations": ["mcp.call"] if name == "dev" else ["mailbox.inbox"],
        "context": [],
    }
    return pool


@pytest.fixture
def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kernel]:
    monkeypatch.setattr(base, "GRANTS", MCP_GRANTS)
    monkeypatch.setattr(base, "pool", pool_for)
    monkeypatch.setattr(base, "descriptors", descriptors)
    monkeypatch.setattr(base, "handlers", lambda _: handlers(Mcp(config())))
    instance = base.build_kernel(tmp_path, monkeypatch, SESSION, None)  # type: ignore[arg-type]
    path = tmp_path / "ledger-secret"
    path.write_text(BOUND + "\n")
    path.chmod(0o600)
    instance.credentials = Credentials(
        CredentialsConfig.model_validate(
            {
                "secrets": {"ledger": {"file": str(path)}},
                "bindings": [{"purpose": "tool:ledger-token", "default": True, "secret": "ledger"}],
            }
        )
    )
    try:
        yield instance
    finally:
        instance.database.close()


def run_member(kernel: Kernel, member: str, arguments: dict[str, Any]) -> Any:
    results: list[Any] = []

    async def script(client: Any, request: Any) -> SessionResult:
        results.append(await call(client, "mcp-call", **arguments))
        return SessionResult(text="Done.", is_error=False)

    SESSION.scripts.append(script)
    with kernel.database.read() as conn:
        definition = conn.exec_driver_sql(
            "SELECT definition_json FROM triggers WHERE trigger_id=?", (f"{member}.t0",)
        ).scalar_one()
    template = json.loads(definition)["template"]
    request = AgentRunRequest.model_validate(
        {**template, "request_id": f"{member}.run-{next(base.STEPS)}"}
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    AgentRunRuntime(kernel).execute(task_id)
    return results[0]


@pytest.mark.loopback
def test_through_the_kernel_a_call_needs_the_grant(
    kernel: Kernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = args("add_entry", account="a", cents=9)
    ok = run_member(kernel, "eng.dev.0", arguments)
    assert not ok.is_error, base.text(ok)
    assert ok.structured_content["structured"] == {"account": "a", "cents": 9, "ok": True}
    denied = run_member(kernel, "eng.product.0", arguments)
    assert denied.is_error


@pytest.mark.loopback
def test_through_the_kernel_the_bound_secret_reaches_the_server_only(kernel: Kernel) -> None:
    ok = run_member(kernel, "eng.dev.0", args("credential_check"))
    assert not ok.is_error, base.text(ok)
    assert ok.structured_content["structured"]["present"] is True
    with kernel.database.read() as conn:
        stored = json.dumps([tuple(r) for r in conn.exec_driver_sql("SELECT * FROM operations")])
    assert BOUND not in stored and BOUND not in json.dumps(ok.structured_content)
