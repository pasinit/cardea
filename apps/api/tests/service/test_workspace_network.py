"""A session's workspace network (ADR-042): a unit with its own loopback that reaches the tool
endpoint on a Unix socket, the profile a run with a workspace runs under, and what the
session's shell is given there. Portable; the unit itself is tested on Debian
(`tests/hosts/test_confined_debian.py`)."""

import asyncio
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_agent_runs
from mcp import types
from pydantic import ValidationError
from test_agent_runs import kernel, session, submit, tools
from test_confined import WorkerHost, finished
from test_harness_contract import request as harness_request

from cardea.hosts import launcher
from cardea.runtime import workspace
from cardea.runtime.agent_session import INHERITED, ClaudeAgentSession
from cardea.runtime.harness import HarnessResult, HarnessWorkspace
from cardea.service import loopback
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.confined import ConfinedAgentSession, Workers, job_id
from cardea.service.database import Fault
from cardea.service.harnesses import HarnessEntry
from cardea.service.kernel import Kernel
from cardea.service.models import AgentSessionConfig, ServiceConfig
from cardea.service.server import start_harnesses
from cardea.service.tool_endpoint import ToolEndpoint

__all__ = ["kernel", "session", "tools"]


@pytest.fixture(autouse=True)
def repository_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs here may name the `app` repository (a workspace needs its `repo:` grant)."""
    monkeypatch.setattr(test_agent_runs, "GRANTS", (*test_agent_runs.GRANTS, "repo:app"))


@pytest.fixture
def sockets() -> Iterator[Path]:
    """A directory for sockets: AF_UNIX paths are short, and pytest's own may not be."""
    with tempfile.TemporaryDirectory(prefix="cdw-", dir="/tmp") as directory:
        os.chmod(directory, 0o711)
        yield Path(directory)


async def no_call(name: str, arguments: dict[str, Any], gone: Any) -> types.CallToolResult:
    return types.CallToolResult(content=[], is_error=True)


def over(path: Path, method: str, route: str, token: str | None, **options: Any) -> httpx.Response:
    """A request the way the sandbox's bridge delivers it: the Unix socket, the address the
    session's URLs name in the Host header."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    host = f"{launcher.ENDPOINT_ADDRESS}:{launcher.ENDPOINT_PORT}"
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(path)), headers=headers) as client:
        return client.request(method, f"http://{host}{route}", **options)


LISTING = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


# The tool endpoint on a Unix socket


def test_a_unix_socket_is_owner_only_from_the_moment_it_exists(sockets: Path) -> None:
    path = sockets / "job.sock"

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    path.write_text("a stale file from an earlier start")
    server = loopback.start_unix(app, path, "test-unix")
    try:
        assert stat.S_ISSOCK(path.stat().st_mode) and stat.S_IMODE(path.stat().st_mode) == 0o600
        assert over(path, "GET", "/", None).status_code == 204
        # Nothing is left of the private directory the socket was bound in.
        assert [p.name for p in sockets.iterdir()] == ["job.sock"]
    finally:
        loopback.stop(server)


def test_the_tool_endpoint_listens_on_its_socket_with_the_same_token_and_routes(
    sockets: Path,
) -> None:
    socket_path = sockets / f"{'a' * 32}.sock"

    async def upload(content: bytes) -> dict[str, Any]:
        return {"name": "change.bundle", "bytes": len(content)}

    with ToolEndpoint(
        [], no_call, launcher.ENDPOINT_ADDRESS, upload=upload, socket=socket_path
    ) as endpoint:
        # The session's URLs name the address and port its unit's bridge gives the socket.
        assert endpoint.url == f"http://{launcher.ENDPOINT_ADDRESS}:{launcher.ENDPOINT_PORT}/mcp"
        assert endpoint.upload_url.endswith(f":{launcher.ENDPOINT_PORT}/objects")
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        for route in ("/mcp", "/objects"):
            assert over(socket_path, "POST", route, None, content=b"{}").status_code == 401
            assert over(socket_path, "POST", route, "wrong", content=b"{}").status_code == 401
        listed = over(socket_path, "POST", "/mcp", endpoint.token, json=LISTING, headers=ACCEPT)
        assert listed.status_code == 200 and endpoint.listings == 1
        stored = over(socket_path, "POST", "/objects", endpoint.token, content=b"bundle")
        assert stored.status_code == 201 and stored.json()["bytes"] == 6
    # Gone with the attempt.
    assert not socket_path.exists()


@pytest.mark.loopback
def test_a_session_whose_unit_has_a_route_keeps_its_tcp_endpoint() -> None:
    with ToolEndpoint([], no_call) as endpoint:
        assert endpoint.socket is None and endpoint.port not in (0, launcher.ENDPOINT_PORT)


# The profile a run with a workspace runs under


def installed() -> dict[str, Any]:
    return {
        "profiles": {
            "session": {"network": {"policy": "model_api_only"}, "sha256": "p-s"},
            "workspace": {"network": {"policy": "workspace"}, "sha256": "p-w"},
        },
        "workers": {"agent": ["session"], "agent-workspace": ["workspace"]},
    }


def confined(host: WorkerHost, **changes: Any) -> ConfinedAgentSession:
    host.installed = installed()
    options: dict[str, Any] = {"workspace": ("workspace", "agent-workspace"), **changes}
    return ConfinedAgentSession(Workers(host), "session", "agent", "m", **options)


def test_a_run_with_a_workspace_runs_under_the_workspace_profile_and_a_run_without_does_not() -> (
    None
):
    harness = confined(WorkerHost())
    assert harness.selected(True) == ("workspace", "agent-workspace")
    assert harness.selected(False) == ("session", "agent")
    # A harness that names no workspace profile keeps its own for every run.
    assert confined(WorkerHost(), workspace=None).selected(True) == ("session", "agent")


def test_the_endpoint_is_a_socket_only_where_the_selected_profile_has_no_route() -> None:
    harness = confined(WorkerHost())
    job = job_id("session", "task-1:1")
    assert harness.endpoint_socket("task-1:1", True) == launcher.ENDPOINT_SOCKETS / f"{job}.sock"
    assert harness.endpoint_socket("task-1:1", False) is None
    assert confined(WorkerHost(), workspace=None).endpoint_socket("task-1:1", True) is None


def test_the_workspace_profile_must_be_installed_for_a_run_with_a_workspace() -> None:
    host = WorkerHost()
    harness = confined(host)
    harness.check(True)
    harness.check(False)
    host.installed["profiles"].pop("workspace")
    harness.workers._installed = None  # the kernel reads the profiles again each minute
    with pytest.raises(Fault) as refused:
        harness.check(True)
    assert refused.value.code == "worker_profile_not_installed"
    harness.check(False)  # a run without a workspace never needed it


def test_a_confined_session_with_a_workspace_starts_in_the_workspace_profile() -> None:
    host = WorkerHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": 1}})
    harness = confined(host)
    space = HarnessWorkspace(repositories=("app",), upload_url="http://127.0.11.1:18211/objects")
    asyncio.run(harness.run(harness_request(workspace=space)))
    asyncio.run(harness.run(harness_request(job_key="task-2:1")))
    assert [(s["profile"], s["worker"]) for s in host.starts] == [
        ("workspace", "agent-workspace"),
        ("session", "agent"),
    ]


def test_a_per_agent_cache_is_keyed_by_the_principal_the_helper_is_told_not_the_worker() -> None:
    class AgentHost(WorkerHost):
        def start_confined(
            self,
            job: str,
            content: bytes,
            deadline: float,
            profile: str,
            worker: str,
            inputs: list[dict[str, str]] | None = None,
            agent: str | None = None,
        ) -> None:
            super().start_confined(job, content, deadline, profile, worker)
            self.starts[-1]["agent"] = agent

    host = AgentHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": 1}})
    harness = confined(host)
    host.installed["profiles"]["workspace"]["cache_per_agent"] = True
    assert harness.workers.keys_cache_by_agent("workspace")
    assert not harness.workers.keys_cache_by_agent("session")
    assert not harness.workers.keys_cache_by_agent("missing")
    space = HarnessWorkspace(repositories=("app",), upload_url="http://127.0.11.1:18211/objects")
    asyncio.run(harness.run(harness_request(workspace=space, agent_id="eng.dev.0")))
    # The session profile keeps one cache or none: it is not told, and nothing breaks for a
    # host that does not take the argument.
    asyncio.run(harness.run(harness_request(job_key="task-2:1", agent_id="eng.dev.0")))
    asyncio.run(harness.run(harness_request(job_key="task-3:1", workspace=space)))
    assert [(s["profile"], s["agent"]) for s in host.starts] == [
        ("workspace", "eng.dev.0"),
        ("session", None),
        ("workspace", None),  # no principal: the helper refuses it for a per-agent profile
    ]
    # The principal reaches the helper only; the worker's own document does not carry it.
    assert all("agent_id" not in s["payload"]["request"] for s in host.starts)


def test_a_principal_is_one_directory_name_in_the_harness_request() -> None:
    assert harness_request(agent_id="eng.dev:0-a").agent_id == "eng.dev:0-a"
    for bad in ("", "..", "a/b", ".hidden", "a" * 129):
        with pytest.raises(ValidationError):
            harness_request(agent_id=bad)


def test_a_workspace_run_listens_on_the_socket_the_helper_binds(
    kernel: Kernel, session: Any, sockets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel creates the attempt's endpoint where the helper looks for it, and the
    session reaches it by the address its profile bridges."""
    monkeypatch.setattr(launcher, "ENDPOINT_SOCKETS", sockets)
    seen: list[Any] = []
    principals: list[str | None] = []

    class Session(ConfinedAgentSession):
        async def run(self, request: Any) -> HarnessResult:
            path = launcher.endpoint_socket(self.job(request.job_key))
            reply = over(path, "POST", "/mcp", request.mcp_token, json=LISTING, headers=ACCEPT)
            seen.append((request.mcp_url, path, reply.status_code, path.exists()))
            principals.append(request.agent_id)
            return HarnessResult(text="done", success=True, turns=1)

    host = WorkerHost()
    harness = Session(
        Workers(host), "session", "agent", "m", workspace=("workspace", "agent-workspace")
    )
    host.installed = installed()
    kernel.session = harness
    kernel.endpoint_host = launcher.ENDPOINT_ADDRESS
    task = submit(kernel, workspace={"repositories": ["app"]})
    assert AgentRunRuntime(kernel).execute(task) == "succeeded"
    ((url, path, status, existed),) = seen
    assert url == f"http://{launcher.ENDPOINT_ADDRESS}:{launcher.ENDPOINT_PORT}/mcp"
    assert path.parent == sockets and status == 200 and existed
    assert not path.exists()  # removed with the attempt
    # The attempt is told which agent principal it is, for a cache of that principal's own.
    assert principals == ["agent"]


@pytest.mark.loopback
def test_a_run_without_a_workspace_keeps_its_tcp_endpoint(
    kernel: Kernel, session: Any, sockets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher, "ENDPOINT_SOCKETS", sockets)
    host = WorkerHost()
    harness = confined(host)
    kernel.session = harness
    session.scripts = []
    seen: list[str] = []

    async def run(request: Any) -> HarnessResult:
        seen.append(request.mcp_url)
        return HarnessResult(text="done", success=True, turns=1)

    monkeypatch.setattr(harness, "run", run)
    assert AgentRunRuntime(kernel).execute(submit(kernel)) == "succeeded"
    (url,) = seen
    assert url.startswith("http://127.0.0.1:") and not url.endswith(
        f":{launcher.ENDPOINT_PORT}/mcp"
    )
    assert list(sockets.iterdir()) == []


# Configuration


def test_the_workspace_profile_is_configured_with_its_worker_and_with_a_confined_session() -> None:
    config = AgentSessionConfig(
        confined_profile="session",
        confined_worker="agent",
        workspace_profile="workspace",
        workspace_worker="agent-workspace",
    )
    assert (config.workspace_profile, config.workspace_worker) == ("workspace", "agent-workspace")
    with pytest.raises(ValidationError):  # a profile and a worker, or neither
        AgentSessionConfig(
            confined_profile="session", confined_worker="agent", workspace_profile="workspace"
        )
    with pytest.raises(ValidationError):
        AgentSessionConfig(
            confined_profile="session", confined_worker="agent", workspace_worker="agent-workspace"
        )
    with pytest.raises(ValidationError):  # only a confined session has a workspace profile
        AgentSessionConfig(
            oauth_token_file=Path("/etc/cardea/token"),
            workspace_profile="workspace",
            workspace_worker="agent-workspace",
        )


def service_config(**session: Any) -> ServiceConfig:
    return ServiceConfig(
        data_dir=Path("/var/lib/cardea"),
        spiffe_socket="unix:///run/spire/agent.sock",
        trust_domain="cardea.internal",
        runtime_spiffe_id="spiffe://cardea.internal/runtime/kernel",
        host_execution=True,
        agent_session=AgentSessionConfig(
            confined_profile="session", confined_worker="agent", **session
        ),
    )


def test_the_service_builds_its_session_with_the_workspace_profile() -> None:
    workers = Workers(WorkerHost())
    plain = start_harnesses(service_config(), workers)
    with_workspace = start_harnesses(
        service_config(workspace_profile="workspace", workspace_worker="agent-workspace"), workers
    )
    assert plain is not None and with_workspace is not None
    (a,), (b,) = plain.all(), with_workspace.all()
    assert isinstance(a, ConfinedAgentSession) and isinstance(b, ConfinedAgentSession)
    assert a.workspace is None and b.workspace == ("workspace", "agent-workspace")


def test_a_registry_entry_names_the_workspace_profile_of_its_confinement() -> None:
    entry = HarnessEntry.model_validate(
        {
            "id": "claude",
            "kind": "claude-agent-sdk",
            "package": {"name": "claude-agent-sdk", "version": "0.2.163"},
            "confined": {
                "profile": "session",
                "worker": "agent",
                "workspace": {"profile": "workspace", "worker": "agent-workspace"},
            },
            "default_model": "m",
            "models": {"m": {}},
        }
    )
    assert entry.confined is not None and entry.confined.workspace is not None
    assert entry.confined.workspace.profile == "workspace"
    bare = json.loads(entry.model_dump_json())
    bare["confined"].pop("workspace")
    assert HarnessEntry.model_validate(bare).confined.workspace is None  # type: ignore[union-attr]


# What the session's shell is given


def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain: bool = True) -> str:
    root = "/opt/cardea-try/toolchain/" + "0" * 64
    environment: dict[str, Any] = {
        "scenarios": {"t": {"argv": ["/usr/bin/make"], "timeout_seconds": 5}}
    }
    if toolchain:
        environment["toolchain"] = {"path": root, "sha256": "0" * 64}
    path = tmp_path / "repositories.json"
    path.write_text(
        json.dumps(
            {
                "repositories": {
                    "app": {"source": "/x/app.git", "environment": environment},
                    "docs": {"source": "/x/docs.git"},
                }
            }
        )
    )
    path.chmod(0o600)
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(path))
    return root


def test_the_shell_gets_the_repositories_toolchain_on_its_path_as_env_try_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = registry(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", "/usr/bin")
    shell = workspace.environment(tmp_path, "http://u/objects", "t", None, ("app", "docs"))
    assert shell["PATH"] == (
        f"{tmp_path / workspace.BIN}:{root}/usr/local/bin:{root}/usr/bin:{root}/bin:/usr/bin"
    )
    # The same directories, in the same order, `env.try` puts first.
    from cardea_env_ops import try_

    scenario = try_.environment(tmp_path, workspace_catalog(tmp_path))["PATH"]
    assert scenario.startswith(f"{root}/usr/local/bin:{root}/usr/bin:{root}/bin:")


def workspace_catalog(tmp_path: Path) -> Any:
    from cardea.service import repositories

    loaded = repositories.load()
    assert loaded is not None
    return loaded.repositories["app"].environment


def test_without_a_toolchain_or_registry_the_path_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    expected = f"{tmp_path / workspace.BIN}:/usr/bin"
    registry(tmp_path, monkeypatch, toolchain=False)
    assert workspace.environment(tmp_path, "u", "t", None, ("app",))["PATH"] == expected
    monkeypatch.delenv("CARDEA_REPOSITORIES")
    assert workspace.environment(tmp_path, "u", "t", None, ("app",))["PATH"] == expected
    assert workspace.environment(tmp_path, "u", "t")["PATH"] == expected


def test_the_session_hands_its_shell_the_toolchain_and_the_profiles_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = registry(tmp_path, monkeypatch)
    for name in ("UV_CACHE_DIR", "XDG_CACHE_HOME", "MYPY_CACHE_DIR", "UV_LINK_MODE"):
        assert name in INHERITED
    monkeypatch.setenv("UV_CACHE_DIR", "/cache/uv")
    monkeypatch.setenv("SECRET_TOKEN", "x")
    space = HarnessWorkspace(repositories=("app",), upload_url="http://u/objects")
    options = ClaudeAgentSession(model="m", oauth_token="t").options(
        harness_request(workspace=space), tmp_path
    )
    env = options["env"]
    # Inherited names are left alone (the SDK passes the worker's own); the rest are blanked.
    assert "UV_CACHE_DIR" not in env and env["SECRET_TOKEN"] == ""
    assert f"{root}/usr/bin" in env["PATH"].split(":")


def test_the_prompt_teaches_the_workspace_loop_only_where_the_unit_can_run_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(workspace.NETWORK_ENV, raising=False)
    closed = workspace.instructions(("app",))
    assert "no network" in closed and "env.try" in closed and "cardea-change" in closed
    assert "make test-changed" not in closed
    monkeypatch.setenv(workspace.NETWORK_ENV, "workspace")
    open_ = workspace.instructions(("app",))
    assert "no network" not in open_ and "make test-changed" in open_
    assert "package registries" in open_ and "your claim, not evidence" in open_
    # Reviewed and merged heads still go through env.try, once each.
    assert "once on the head you push for review and once on the head you merge" in open_
    assert "cardea-change" in open_ and "vcs.push_branch" in open_
    assert workspace.NETWORK_ENV == launcher.NETWORK_ENV
