"""The workspace network (ADR-042) with the model proxy and egress (ADR-043): what neither
branch alone covered.

- A workspace session's unit has no route to any address; its tool endpoint arrives on a Unix
  socket bridged to `127.0.11.1:18211`. The model proxy URL and the egress route are served
  there too, at that address, for a subscription session (pass-through, its profile loads the
  token) and for an API-key session (keyless profile).
- The endpoint's tokens each open only their own routes: the attempt's token the tools, the
  uploads, the model and egress routes; the commands token only `/commands`.
"""

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_egress
from fake_anthropic import FakeAnthropic
from test_confined import WorkerHost
from test_egress import NOTES_KEY, Upstream, kernel, session, upstream
from test_workspace_network import ACCEPT, LISTING, installed, over

from cardea.hosts import launcher
from cardea.runtime.harness import HarnessRequest, HarnessResult
from cardea.service import model_proxy
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.calls import Holds, ModelCall
from cardea.service.confined import ConfinedAgentSession, Workers
from cardea.service.credentials import Credentials
from cardea.service.egress import EgressAccess, EgressRoute
from cardea.service.gateway import Gateway
from cardea.service.harnesses import IMPLICIT_ID, ModelEntry
from cardea.service.kernel import Kernel
from cardea.service.models import AgentRunRequest, CredentialsConfig, EgressUpstream, ModelPrice
from cardea.service.tool_endpoint import ToolEndpoint

__all__ = ["kernel", "session", "upstream"]

pytestmark = pytest.mark.loopback

PRICE = ModelPrice(input_usd_per_mtok=3.0, output_usd_per_mtok=15.0)
SUBSCRIPTION = "fake-subscription-token-of-the-workspace-session"
API_KEY = "fake-api-key-bound-to-the-workspace-session"
ADDRESS = f"http://{launcher.ENDPOINT_ADDRESS}:{launcher.ENDPOINT_PORT}"


@pytest.fixture(autouse=True)
def repository_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs here name the `app` repository (a workspace needs its `repo:` grant)."""
    monkeypatch.setattr(test_egress, "GRANTS", (*test_egress.GRANTS, "repo:app"))


@pytest.fixture
def sockets() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="cdw-", dir="/tmp") as directory:
        os.chmod(directory, 0o711)
        yield Path(directory)


@pytest.fixture
def anthropic() -> Iterator[FakeAnthropic]:
    with FakeAnthropic(repeat=True) as fake:
        yield fake


def workspace_kernel(
    kernel: Kernel,
    anthropic: FakeAnthropic,
    harness: ConfinedAgentSession,
    *,
    credential: bool,
    sockets: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kernel whose confined harness runs workspace sessions under a `workspace` profile
    that loads a subscription token (`credential`) or none, served by the model proxy."""
    monkeypatch.setattr(launcher, "ENDPOINT_SOCKETS", sockets)
    host = harness.workers.host
    assert isinstance(host, WorkerHost)
    host.installed = installed()
    host.installed["profiles"]["workspace"]["credential"] = credential
    kernel.session = harness
    kernel.endpoint_host = launcher.ENDPOINT_ADDRESS
    assert kernel.harnesses is not None and kernel.credentials is not None
    entry = kernel.harnesses.entries[IMPLICIT_ID]
    kernel.harnesses.entries[IMPLICIT_ID] = entry.model_copy(
        update={"model_proxy": True, "models": {"model-a": ModelEntry(price=PRICE)}}
    )
    # The fixture's bindings stay (the notes upstream's key); the provider is the fake.
    config = kernel.credentials.config.model_copy(update={"model_upstream": anthropic.base_url})
    kernel.credentials = Credentials(config)


MESSAGE = {"model": "model-a", "max_tokens": 16, "messages": []}


@pytest.mark.parametrize("subscription", [True, False], ids=["subscription", "api_key"])
def test_a_workspace_session_reaches_the_model_proxy_and_egress_where_its_unit_bridges_them(
    kernel: Kernel,
    session: Any,
    upstream: Upstream,
    anthropic: FakeAnthropic,
    sockets: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscription: bool,
) -> None:
    seen: list[HarnessRequest] = []
    statuses: dict[str, int] = {}

    class Session(ConfinedAgentSession):
        async def run(self, request: HarnessRequest) -> HarnessResult:
            seen.append(request)
            path = launcher.endpoint_socket(self.job(request.job_key))
            assert request.model_url is not None
            # The session talks to the addresses its URLs name; its unit's bridge carries them.
            assert request.model_url == ADDRESS and request.mcp_url == f"{ADDRESS}/mcp"
            proof: dict[str, str] = (
                {"Authorization": f"Bearer {SUBSCRIPTION}", "x-cardea-attempt": request.mcp_token}
                if request.model_passthrough
                else {"Authorization": f"Bearer {request.mcp_token}"}
            )
            reply = over(path, "POST", "/v1/messages", None, headers=proof, json=MESSAGE)
            statuses["model"] = reply.status_code
            # The egress route is on the same address: `/http/<upstream>/...`.
            base = request.mcp_url.removesuffix("/mcp")
            assert base == ADDRESS
            reply = over(path, "GET", "/http/notes/v1/items", request.mcp_token)
            statuses["egress"] = reply.status_code
            listed = over(path, "POST", "/mcp", request.mcp_token, json=LISTING, headers=ACCEPT)
            statuses["mcp"] = listed.status_code
            return HarnessResult(text="done", success=True, turns=1)

    host = WorkerHost()
    harness = Session(
        Workers(host), "session", "agent", "model-a", workspace=("workspace", "agent-workspace")
    )
    workspace_kernel(
        kernel,
        anthropic,
        harness,
        credential=subscription,
        sockets=sockets,
        monkeypatch=monkeypatch,
    )
    if not subscription:
        # An API-key session holds no key: the kernel adds the one bound to the caller.
        keyfile = sockets / "api-key"
        keyfile.write_text(API_KEY + "\n")
        keyfile.chmod(0o600)
        assert kernel.credentials is not None
        config = kernel.credentials.config
        kernel.credentials = Credentials(
            CredentialsConfig.model_validate(
                {
                    "secrets": {
                        **{k: v.model_dump(mode="json") for k, v in config.secrets.items()},
                        "workspace-key": {"file": str(keyfile)},
                    },
                    "bindings": [
                        *(b.model_dump(mode="json", exclude_none=True) for b in config.bindings),
                        {"purpose": "model:anthropic", "default": True, "secret": "workspace-key"},
                    ],
                    "model_upstream": anthropic.base_url,
                }
            )
        )
    request = AgentRunRequest.model_validate(
        {
            "request_id": "workspace-run",
            "agent_id": "agent",
            "namespace": "test",
            "objective": "Work in the workspace",
            "instructions": "Use the model and the notes API.",
            "operations": ["listings.search"],
            "grants": list(test_egress.GRANTS),
            "attempt_timeout_seconds": 30,
            "workspace": {"repositories": ["app"]},
        }
    )
    task = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    assert AgentRunRuntime(kernel).execute(task) == "succeeded"
    (received,) = seen
    # The workspace profile decided the mode: its credential makes a subscription session.
    assert received.model_passthrough is (True if subscription else None)
    assert statuses == {"model": 200, "egress": 200, "mcp": 200}
    (sent,) = anthropic.messages()
    if subscription:
        assert sent.headers["authorization"] == f"Bearer {SUBSCRIPTION}"
        assert "x-api-key" not in sent.headers and "x-cardea-attempt" not in sent.headers
    else:
        assert sent.headers["x-api-key"] == API_KEY and "authorization" not in sent.headers
    # The egress key reached its upstream, bound to the run's supervisor, and nothing else did.
    (call,) = upstream.received
    assert call["headers"]["authorization"] == f"Bearer {NOTES_KEY}"
    assert not (sockets / f"{harness.job(received.job_key)}.sock").exists()


# Each token opens only its own routes


def test_each_token_opens_only_its_own_routes() -> None:
    async def record(content: bytes) -> dict[str, Any]:
        return {"stored": len(content)}

    async def upload(content: bytes) -> dict[str, Any]:
        return {"name": "change.bundle", "bytes": len(content)}

    async def no_call(name: str, arguments: dict[str, Any], gone: Any) -> Any:
        raise AssertionError("no tool is called")

    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})

    calls: list[ModelCall] = []
    holds = Holds()

    def gateway(app: Any, token: str) -> Gateway:
        def model(proof: str) -> Any:
            return model_proxy.ModelRoute(
                task_id="task",
                attempt=1,
                namespace="test",
                upstream="https://provider.invalid",
                authorize=lambda name, header: model_proxy.ModelAccess(
                    "s", PRICE, None if header else "fake-key"
                ),
                reserve=lambda amount: holds.reserve("task", amount, 1.0, lambda: 0.0),
                record=lambda call, refused: calls.append(call),
                passthrough=proof == "header",
                transport=httpx.MockTransport(provider),
            )

        egress = EgressRoute(
            task_id="task",
            attempt=1,
            namespace="test",
            upstreams={"notes": EgressUpstream(base_url="https://notes.invalid")},
            authorize=lambda name: EgressAccess("s", "fake-egress-key"),
            record=lambda call, refused: None,
            transport=httpx.MockTransport(provider),
        )
        return Gateway(app, token, model, egress)

    with ToolEndpoint([], no_call, upload=upload, commands=record, gateway=gateway) as endpoint:
        attempt, commands = endpoint.token, endpoint.commands_token
        assert attempt != commands
        base = endpoint.base_url
        body = {"model": "model-a", "max_tokens": 16, "messages": []}

        def post(route: str, **options: Any) -> int:
            headers = options.pop("headers", {})
            return httpx.post(base + route, headers=headers, timeout=10, **options).status_code

        def bearer(token: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {token}"}

        def get(route: str, token: str | None) -> int:
            return httpx.get(
                base + route, headers=bearer(token) if token else {}, timeout=10
            ).status_code

        def listing(token: str | None) -> int:
            headers = {**ACCEPT, **(bearer(token) if token else {})}
            return post("/mcp", json=LISTING, headers=headers)

        # The attempt's token: tools, uploads, the model, egress. Not commands.
        assert listing(attempt) == 200
        assert post("/objects", content=b"bundle", headers=bearer(attempt)) == 201
        assert post("/v1/messages", json=body, headers=bearer(attempt)) == 200
        assert get("/http/notes/v1/items", attempt) == 200
        assert post("/commands", content=b"[]", headers=bearer(attempt)) == 401
        # The commands token: only `/commands`, and nothing else the gateway serves.
        assert post("/commands", content=b"[]", headers=bearer(commands)) == 201
        assert listing(commands) == 401
        assert post("/objects", content=b"bundle", headers=bearer(commands)) == 401
        assert post("/v1/messages", json=body, headers=bearer(commands)) == 401
        assert get("/http/notes/v1/items", commands) == 401
        # No token, and a wrong one, open nothing.
        for token in (None, "wrong"):
            assert listing(token) == 401
            assert post("/commands", content=b"[]", headers=bearer(token) if token else {}) == 401
            assert post("/v1/messages", json=body, headers=bearer(token) if token else {}) == 401
            assert get("/http/notes/v1/items", token) == 401
        # A subscription session proves its attempt by header beside its own `Authorization`:
        # the model route takes it; no other route does, and the commands token never does.
        own = {"Authorization": f"Bearer {SUBSCRIPTION}"}
        assert post("/v1/messages", json=body, headers={**own, "x-cardea-attempt": attempt}) == 200
        assert post("/v1/messages", json=body, headers={**own, "x-cardea-attempt": commands}) == 401
        assert post("/v1/messages", json=body, headers=own) == 401
        assert (
            post("/objects", content=b"bundle", headers={**own, "x-cardea-attempt": attempt}) == 401
        )
        assert post("/commands", content=b"[]", headers={"x-cardea-attempt": attempt}) == 401
        assert listing(None) == 401
    # Only the two calls that proved the attempt reached the provider (and were recorded).
    assert [c.outcome for c in calls].count("ok") == 2


def test_the_model_url_is_the_bridged_address_for_a_socket_endpoint(sockets: Path) -> None:
    async def no_call(name: str, arguments: dict[str, Any], gone: Any) -> Any:
        raise AssertionError

    with ToolEndpoint(
        [], no_call, launcher.ENDPOINT_ADDRESS, socket=sockets / "a.sock"
    ) as endpoint:
        assert endpoint.base_url == ADDRESS == f"http://127.0.11.1:{launcher.ENDPOINT_PORT}"
        assert endpoint.url == f"{ADDRESS}/mcp" and endpoint.commands_url == f"{ADDRESS}/commands"
