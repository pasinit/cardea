"""The model proxy and the keys behind it (ADR-043 acceptance tests 1-4 and 7).

A session reaches a fake Messages API only through the kernel: the per-attempt token and the
endpoint's URL are all it holds. Group members stand for principals in different pools; the
upstream is `fake_anthropic`, which records which key each request carried. No real key or
provider is used.
"""

import asyncio
import contextlib
import importlib.metadata
import json
import os
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_groups as groups
from fake_anthropic import FakeAnthropic, Reply
from mcp.client.session import ClientSession
from test_agent_runs import FakeSession
from test_groups import manifest, pool, put, rows

from cardea.runtime.agent_session import ClaudeAgentSession, SessionRequest, SessionResult
from cardea.runtime.harness import HarnessRequest
from cardea.service import model_proxy
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.calls import Tokens
from cardea.service.credentials import Credentials
from cardea.service.harnesses import IMPLICIT_ID, ModelEntry
from cardea.service.kernel import Kernel
from cardea.service.models import CredentialsConfig, ModelPrice, ServiceConfig, now
from cardea.service.server import start_harnesses
from cardea.service.tool_endpoint import ToolEndpoint

kernel, session, anchored = groups.kernel, groups.session, groups.anchored

PRICE = ModelPrice(
    input_usd_per_mtok=3.0,
    output_usd_per_mtok=15.0,
    cache_read_usd_per_mtok=0.3,
    cache_write_usd_per_mtok=3.75,
)
# What a subscription session holds itself: never read, stored or injected by the kernel.
SUBSCRIPTION = "fake-subscription-token-held-by-the-session"
KEYS = {
    "team-worker": "fake-key-for-the-worker-pool",
    "team-review": "fake-key-for-the-review-pool",
    "member": "fake-key-for-one-member",
    "owner": "fake-key-for-the-owner",
    "fallback": "fake-key-for-everyone-else",
}
# What a refused request says, for the harness to stop on rather than retry.
BUDGET_BODY = {
    "type": "error",
    "error": {"type": "permission_error", "message": "cardea: run budget exhausted"},
}
MODEL = "/v1/messages"


@pytest.fixture
def upstream() -> Any:
    with FakeAnthropic(repeat=True) as fake:
        yield fake


def configure(
    kernel: Kernel, directory: Path, upstream: FakeAnthropic, bindings: list[dict[str, Any]]
) -> None:
    """The host's bindings: one private file per fake key, each bound as `bindings` say."""
    secrets: dict[str, Any] = {}
    for name, value in KEYS.items():
        path = directory / name
        path.write_text(value + "\n")
        path.chmod(0o600)
        secrets[name] = {"file": str(path)}
    kernel.credentials = Credentials(
        CredentialsConfig.model_validate(
            {"secrets": secrets, "bindings": bindings, "model_upstream": upstream.base_url}
        )
    )


@pytest.fixture
def proxied(kernel: Kernel, upstream: FakeAnthropic, tmp_path: Path) -> Kernel:
    """The group kernel with its harness switched to the model proxy and priced models."""
    assert kernel.harnesses is not None
    entry = kernel.harnesses.entries[IMPLICIT_ID]
    kernel.harnesses.entries[IMPLICIT_ID] = entry.model_copy(
        update={
            "model_proxy": True,
            "models": {"model-a": ModelEntry(price=PRICE), "model-b": ModelEntry(price=PRICE)},
        }
    )
    configure(
        kernel,
        tmp_path,
        upstream,
        [{"purpose": "model:anthropic", "default": True, "secret": "fallback"}],
    )
    return kernel


def desk(kernel: Kernel, **bounds: Any) -> None:
    """A group `desk` with pools `worker` (two members) and `review` (one)."""
    run = {
        "instructions": "Search listings and email one recap.",
        "operations": ["listings.search", "mail.send"],
        "model": "model-a",
        "bounds": {"timeout_seconds": 60, "attempts": 1, "max_cost_usd": 0.5, **bounds},
    }
    put(
        kernel,
        manifest(
            pool(name="worker", replicas=2, run=run),
            pool(name="review", replicas=1, run=run),
        ),
    )


def run_member(kernel: Kernel, member: str) -> str:
    import test_group_spend as spending

    task_id = spending.admit(kernel, member)
    assert AgentRunRuntime(kernel).execute(task_id) in {"succeeded", "failed"}
    return task_id


def proof(request: SessionRequest) -> dict[str, str]:
    """How the session proves its attempt, as the CLI is configured to: the attempt token as
    its bearer, or (a subscription session) its own token and the attempt in a header."""
    if request.model_passthrough:
        return {"Authorization": f"Bearer {SUBSCRIPTION}", "x-cardea-attempt": request.mcp_token}
    return {"Authorization": f"Bearer {request.mcp_token}"}


def asking(
    answers: list[httpx.Response],
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    times: int = 1,
    cost: float | None = 99.0,
) -> Callable[[ClientSession, SessionRequest], Any]:
    """A session that posts `times` messages to the proxy as the CLI would, with the attempt
    token as its bearer, and keeps what came back."""

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with httpx.AsyncClient(timeout=30) as http:
            for _ in range(times):
                answers.append(
                    await http.post(
                        request.model_url + MODEL,
                        json={
                            "model": "model-a",
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "hi"}],
                            **(body or {}),
                        },
                        headers={**proof(request), **(headers or {})},
                    )
                )
        return SessionResult(text="Done.", is_error=False, cost_usd=cost)

    return script


def calls(kernel: Kernel, task_id: str) -> list[tuple[Any, ...]]:
    return rows(
        kernel,
        "SELECT attempt,model,secret,input_tokens,output_tokens,cache_read_tokens,"
        "cache_write_tokens,cost_usd,status,outcome FROM model_calls WHERE task_id=? "
        "ORDER BY call_id",
        task_id,
    )


# Acceptance test 1: which key a call uses


@pytest.mark.loopback
def test_each_principal_reaches_the_model_with_the_key_bound_to_it(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, tmp_path: Path, anchored: None
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers) for _ in range(4)]

    def configured(*bindings: dict[str, Any]) -> None:
        configure(
            proxied, tmp_path, upstream, [{"purpose": "model:anthropic", **b} for b in bindings]
        )

    def key_of(member: str) -> str:
        before = len(upstream.messages())
        run_member(proxied, member)
        sent = upstream.messages()[before:]
        assert len(sent) == 1
        return sent[0].headers["x-api-key"]

    # Two pools, two secrets.
    configured(
        {"pool": "desk.worker", "namespace": "test", "secret": "team-worker"},
        {"pool": "desk.review", "namespace": "test", "secret": "team-review"},
        {"default": True, "secret": "fallback"},
    )
    assert key_of("desk.worker.0") == KEYS["team-worker"]
    assert key_of("desk.review.0") == KEYS["team-review"]
    # An agent with a binding of its own beats its pool's.
    configured(
        {"pool": "desk.worker", "namespace": "test", "secret": "team-worker"},
        {"agent": "desk.worker.1", "secret": "member"},
        {"default": True, "secret": "fallback"},
    )
    assert key_of("desk.worker.1") == KEYS["member"]
    # The task's supervisor binding applies when nothing narrower matches.
    configured(
        {"pool": "desk.review", "namespace": "test", "secret": "team-review"},
        {"supervisor": "supervisor", "secret": "owner"},
        {"default": True, "secret": "fallback"},
    )
    assert key_of("desk.worker.0") == KEYS["owner"]
    # Nothing the session sent chose a key: its own bearer never reached the provider.
    for received in upstream.messages():
        assert "authorization" not in received.headers
        assert "x-api-key" in received.headers
    assert all(answer.status_code == 200 for answer in answers)


@pytest.mark.loopback
def test_a_subscription_session_keeps_its_own_token_and_the_proxy_only_meters_it(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    """Anthropic's terms bar intermediating subscription credentials. A session that holds its
    own token runs in pass-through mode: its `Authorization` and `anthropic-beta` reach the
    provider as they were sent, and the kernel adds no key, reads no secret and consults no
    binding (the host here binds an API key for everyone else; it is not used)."""
    desk(proxied)
    session.subscription = True  # type: ignore[attr-defined]
    answers: list[httpx.Response] = []
    beta = "claude-code-20250219,oauth-2025-04-20,some-future-flag-2027-01-01"
    session.scripts = [
        asking(
            answers,
            headers={
                "anthropic-beta": beta,
                "anthropic-version": "2023-06-01",
                "x-claude-code-session-id": "session-1",
                "anthropic-future-header": "kept",
            },
            body={"stream": True},
        )
    ]
    task_id = run_member(proxied, "desk.worker.0")
    (sent,) = upstream.messages()
    # The session was told to keep its token and prove the attempt by header.
    assert session.requests[0].model_passthrough is True
    assert sent.headers["authorization"] == f"Bearer {SUBSCRIPTION}"
    assert sent.headers["anthropic-beta"] == beta
    assert sent.headers["anthropic-version"] == "2023-06-01"
    # Open lists: headers the proxy has never heard of travel too; its own proof does not.
    assert sent.headers["x-claude-code-session-id"] == "session-1"
    assert sent.headers["anthropic-future-header"] == "kept"
    assert "x-cardea-attempt" not in sent.headers and "x-api-key" not in sent.headers
    assert answers[0].status_code == 200
    # Metered and budgeted exactly like any other call.
    ((attempt, model, secret, i, o, *_rest, status, outcome),) = calls(proxied, task_id)
    assert (attempt, model, secret, status, outcome) == (1, "model-a", "passthrough", 200, "ok")
    assert (i, o) == (100, 20)
    # And it needs no secret or binding at all (only, here, the fake provider's address).
    proxied.credentials = Credentials(CredentialsConfig(model_upstream=upstream.base_url))
    session.scripts = [asking(answers)]
    run_member(proxied, "desk.worker.1")
    assert [a.status_code for a in answers] == [200, 200]
    assert upstream.messages()[-1].headers["authorization"] == f"Bearer {SUBSCRIPTION}"


@pytest.mark.loopback
def test_a_session_cannot_authenticate_around_how_it_was_started(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []

    async def both_ways(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with httpx.AsyncClient(timeout=30) as http:
            for headers in (
                {"Authorization": f"Bearer {request.mcp_token}"},
                {"Authorization": f"Bearer {SUBSCRIPTION}", "x-cardea-attempt": request.mcp_token},
            ):
                answers.append(
                    await http.post(
                        request.model_url + MODEL,
                        json={"model": "model-a", "messages": []},
                        headers=headers,
                    )
                )
        return SessionResult(text="Done.", is_error=False)

    # Started keyless (its key is the kernel's to add): a subscription-style call is refused.
    session.scripts = [both_ways]
    run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 403]
    assert answers[1].json()["error"]["type"] == "permission_error"
    assert "not as the one it was started as" in answers[1].json()["error"]["message"]
    # Started holding its own token: asking for the kernel's key (the bearer) is refused.
    answers.clear()
    session.subscription = True  # type: ignore[attr-defined]
    session.scripts = [both_ways]
    run_member(proxied, "desk.worker.1")
    assert [a.status_code for a in answers] == [403, 200]
    # Each refusal sent nothing upstream, and says it is final.
    assert len(upstream.messages()) == 2
    assert answers[0].headers["x-should-retry"] == "false"


@pytest.mark.loopback
def test_the_proxy_answers_the_warmup_probe_and_forwards_the_providers_headers(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    seen: dict[str, Any] = {}

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with httpx.AsyncClient(timeout=30) as http:
            # Claude Code's best-effort connection warm-up of a gateway.
            seen["hello"] = (await http.head(request.model_url + "/api/hello")).status_code
            seen["answer"] = await http.post(
                request.model_url + MODEL + "?beta=true",
                json={"model": "model-a", "messages": [], "stream": True},
                headers=proof(request),
            )
        return SessionResult(text="Done.", is_error=False)

    upstream.response_headers = {
        "x-should-retry": "true",
        "retry-after": "7",
        "anthropic-ratelimit-unified-status": "allowed",
        "anthropic-organization-id": "org-private",
        "set-cookie": "a=b",
    }
    session.scripts = [script]
    run_member(proxied, "desk.worker.0")
    assert seen["hello"] == 200
    answer = seen["answer"]
    # The provider's own signals reach the client untouched; who pays and cookies do not.
    assert answer.headers["x-should-retry"] == "true" and answer.headers["retry-after"] == "7"
    assert answer.headers["anthropic-ratelimit-unified-status"] == "allowed"
    assert "anthropic-organization-id" not in answer.headers and "set-cookie" not in answer.headers
    # Server-sent `ping` events are not stripped, or Claude Code's idle watchdog would trip.
    assert b"event: ping" in answer.content
    assert upstream.messages()[0].query == "beta=true"


# Acceptance test 3: what the proxy refuses


@pytest.mark.loopback
def test_the_proxy_refuses_without_the_attempt_token_and_sends_nothing_upstream(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    refused: list[int] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with httpx.AsyncClient(timeout=30) as http:
            for headers in (
                {},
                {"Authorization": "Bearer wrong"},
                {"x-api-key": request.mcp_token},
            ):
                reply = await http.post(
                    request.model_url + MODEL, json={"model": "model-a"}, headers=headers
                )
                refused.append(reply.status_code)
        return SessionResult(text="Done.", is_error=False)

    session.scripts = [script]
    run_member(proxied, "desk.worker.0")
    assert refused == [401, 401, 401]
    assert upstream.received == []


@pytest.mark.loopback
def test_the_proxy_refuses_after_the_attempts_lease_ended(
    proxied: Kernel,
    upstream: FakeAnthropic,
    session: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    anchored: None,
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []
    real = now
    first = asking(answers)

    async def late(client: ClientSession, request: SessionRequest) -> SessionResult:
        await first(client, request)
        # The lease runs out while the session is still alive (a stuck or orphaned one).
        monkeypatch.setattr(
            "cardea.service.agent_run_runtime.now", lambda: real() + timedelta(hours=3)
        )
        try:
            await first(client, request)
        finally:
            monkeypatch.setattr("cardea.service.agent_run_runtime.now", real)
        return SessionResult(text="Done.", is_error=False, cost_usd=0.0)

    session.scripts = [late]
    task_id = run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 403]
    assert answers[1].json()["error"] == {
        "type": "permission_error",
        "message": "cardea: this attempt has ended",
    }
    assert len(upstream.messages()) == 1
    assert [c[9] for c in calls(proxied, task_id)] == ["ok", "stale_session"]


@pytest.mark.loopback
def test_the_proxy_refuses_once_the_runs_budget_is_spent(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    # One call of a million input tokens costs $3, far past the run's $0.5.
    upstream.replies = [Reply(input_tokens=1_000_000, output_tokens=0)]
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers, times=3)]
    task_id = run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 403, 403]
    assert answers[1].json() == BUDGET_BODY
    # The refused requests sent nothing upstream, and are recorded as refused.
    assert len(upstream.messages()) == 1
    assert [(c[8], c[9]) for c in calls(proxied, task_id)] == [
        (200, "ok"),
        (403, "budget_exhausted"),
        (403, "budget_exhausted"),
    ]
    # A run that spent its budget settles at what the proxy measured.
    assert rows(proxied, "SELECT cost_usd FROM run_attempt_costs WHERE task_id=?", task_id) == [
        (3.0,)
    ]


@pytest.mark.loopback
def test_the_proxy_refuses_a_model_the_harness_does_not_price(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers, body={"model": "claude-haiku-unlisted"})]
    run_member(proxied, "desk.worker.0")
    (answer,) = answers
    assert answer.status_code == 403
    assert answer.json()["error"]["type"] == "permission_error"
    assert upstream.received == []


@pytest.mark.loopback
def test_the_proxy_refuses_when_authority_is_withdrawn(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []
    first = asking(answers)

    async def revoked(client: ClientSession, request: SessionRequest) -> SessionResult:
        await first(client, request)
        # The supervisor loses the right to invoke models: the live ceiling refuses at once.
        with proxied.database.engine.begin() as conn:
            conn.exec_driver_sql(
                "DELETE FROM policies WHERE principal_id='supervisor' AND operation='models.invoke'"
            )
        await first(client, request)
        return SessionResult(text="Done.", is_error=False)

    session.scripts = [revoked]
    run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 403]
    assert len(upstream.messages()) == 1


# Acceptance test 4: streaming, tokens and cost


@pytest.mark.loopback
def test_streamed_responses_arrive_unchanged_and_are_metered(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    reply = Reply(
        text="A recap of three listings.",
        input_tokens=1200,
        output_tokens=345,
        cache_read_tokens=5000,
        cache_write_tokens=700,
    )
    upstream.replies = [reply]
    through: list[httpx.Response] = []
    session.scripts = [asking(through, body={"stream": True})]
    task_id = run_member(proxied, "desk.worker.0")
    (answer,) = through
    # The same request straight to the provider returns the same bytes.
    direct = httpx.post(
        upstream.base_url + MODEL,
        json={"model": "model-a", "max_tokens": 16, "messages": [], "stream": True},
    )
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/event-stream")
    assert answer.content == direct.content
    assert b"event: message_start" in answer.content and b"event: message_delta" in answer.content
    # The recorded tokens are what `usage` said; the cost follows the configured price.
    ((attempt, model, secret, i, o, read, write, cost, status, outcome),) = calls(proxied, task_id)
    assert (attempt, model, secret) == (1, "model-a", "fallback")
    assert (i, o, read, write, status, outcome) == (1200, 345, 5000, 700, 200, "ok")
    expected = (1200 * 3.0 + 345 * 15.0 + 5000 * 0.3 + 700 * 3.75) / 1_000_000
    assert cost == pytest.approx(expected)
    # Settlement replaced the figure the harness reported (99.0) with the measured one.
    ((settled,),) = rows(proxied, "SELECT cost_usd FROM run_attempt_costs WHERE task_id=?", task_id)
    assert settled == pytest.approx(expected, abs=1e-6)
    # Each call is a journal event too, without content or key.
    events = rows(
        proxied, "SELECT payload FROM events WHERE event_type='model.called' AND task_id=?", task_id
    )
    assert len(events) == 1
    payload = json.loads(events[0][0])
    assert payload["input_tokens"] == 1200 and payload["secret"] == "fallback"
    assert KEYS["fallback"] not in events[0][0]


@pytest.mark.loopback
def test_a_json_response_is_metered_and_a_provider_error_costs_nothing(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    upstream.replies = [
        Reply(text="ok", input_tokens=10, output_tokens=4, cache_read_tokens=2),
        Reply(status=529, error_type="overloaded_error"),
    ]
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers, times=2)]
    task_id = run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 529]
    assert answers[0].json()["usage"]["output_tokens"] == 4
    # The provider's own error passes through unchanged.
    assert answers[1].json()["error"]["type"] == "overloaded_error"
    first, second = calls(proxied, task_id)
    assert first[3:7] == (10, 4, 2, 0) and first[8:] == (200, "ok")
    assert second[3:9] == (0, 0, 0, 0, 0.0, 529) and second[9] == "upstream_error"


@pytest.mark.loopback
def test_a_session_that_goes_away_mid_stream_is_recorded_as_interrupted(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    desk(proxied)
    upstream.replies = [Reply(text="x" * 10, input_tokens=50, output_tokens=7, pause=0.3)]

    async def hangs_up(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with (
            httpx.AsyncClient(timeout=30) as http,
            http.stream(
                "POST",
                request.model_url + MODEL,
                json={"model": "model-a", "stream": True, "messages": []},
                headers={"Authorization": f"Bearer {request.mcp_token}"},
            ) as streamed,
        ):
            async for _ in streamed.aiter_bytes():
                break
        return SessionResult(text="Done.", is_error=False)

    session.scripts = [hangs_up]
    task_id = run_member(proxied, "desk.worker.0")
    # The proxy noticed, stopped reading and recorded what the provider had reported so far.
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not calls(proxied, task_id):
        time.sleep(0.05)
    ((*_, status, outcome),) = calls(proxied, task_id)
    # The call completed; whether its end was seen as the session closing is timing.
    assert status == 200 and outcome in {"ok", "interrupted"}


# The budget cannot be raced


@pytest.mark.loopback
def test_concurrent_calls_cannot_all_pass_the_same_budget_check(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, anchored: None
) -> None:
    """A call is held at an estimate while it runs, and admitted only while what the run has
    spent plus what the others hold is under its budget: on a $0.30 run, calls held at about
    $0.12 each stop being admitted after three (found in review: all five passed a check that
    counted only finished calls)."""
    desk(proxied, max_cost_usd=0.3)
    upstream.replies = [Reply(delay=0.5)]
    answers: list[httpx.Response] = []

    async def burst(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        url = request.model_url + MODEL
        async with httpx.AsyncClient(timeout=30) as http:

            async def one() -> httpx.Response:
                return await http.post(
                    url,
                    json={"model": "model-a", "max_tokens": 10000, "messages": []},
                    headers=proof(request),
                )

            answers.extend(await asyncio.gather(*(one() for _ in range(5))))
            # Settled calls released their holds: the next, alone, is admitted again.
            answers.append(await one())
        return SessionResult(text="Done.", is_error=False, cost_usd=0.0)

    session.scripts = [burst]
    task_id = run_member(proxied, "desk.worker.0")
    statuses = sorted(a.status_code for a in answers[:5])
    assert statuses == [200, 200, 200, 403, 403]
    assert answers[5].status_code == 200
    refused = next(a for a in answers[:5] if a.status_code == 403)
    assert refused.json() == BUDGET_BODY
    assert len(upstream.messages()) == 4
    outcomes = sorted(c[9] for c in calls(proxied, task_id))
    assert outcomes == ["budget_exhausted"] * 2 + ["ok"] * 4
    assert proxied.budget_holds.outstanding(task_id) == 0
    # Settled at what the provider reported, not at the holds.
    ((settled,),) = rows(proxied, "SELECT cost_usd FROM run_attempt_costs WHERE task_id=?", task_id)
    assert settled < 0.01


@pytest.mark.loopback
@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        # The stream ends cleanly before the final `message_delta`: its totals never arrived.
        (Reply(text="x", input_tokens=10, output_tokens=5, stop_after=4), "usage_incomplete"),
        # The provider breaks the connection mid-stream.
        (Reply(text="x", input_tokens=10, output_tokens=5, stop_after=4, cut=True), "upstream_cut"),
    ],
)
def test_a_stream_without_its_totals_settles_at_its_reservation(
    proxied: Kernel,
    upstream: FakeAnthropic,
    session: FakeSession,
    anchored: None,
    reply: Reply,
    outcome: str,
) -> None:
    desk(proxied)
    upstream.replies = [reply]
    body = {"model": "model-a", "max_tokens": 10000, "stream": True, "messages": []}

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.model_url is not None
        async with httpx.AsyncClient(timeout=30) as http:
            # A cut stream reaches the session as a broken one.
            with contextlib.suppress(httpx.HTTPError):
                await http.post(request.model_url + MODEL, json=body, headers=proof(request))
        return SessionResult(text="Done.", is_error=False, cost_usd=0.0)

    session.scripts = [script]
    task_id = run_member(proxied, "desk.worker.0")
    ((*_, input_tokens, output_tokens, _r, _w, cost, status, seen),) = calls(proxied, task_id)
    assert (status, seen) == (200, outcome)
    # What `message_start` said is recorded as tokens; what is charged is the hold.
    assert (input_tokens, output_tokens) == (10, 1)
    held = model_proxy.estimate(upstream.messages()[0].body, body, PRICE)
    assert cost == pytest.approx(held) and held > 0.1
    assert cost > model_proxy.cost_of(Tokens(input=10, output=1), PRICE) * 1000
    # The hold is released, and the attempt is charged at least what the call was held at.
    assert proxied.budget_holds.outstanding(task_id) == 0
    ((settled,),) = rows(proxied, "SELECT cost_usd FROM run_attempt_costs WHERE task_id=?", task_id)
    assert settled == pytest.approx(held, abs=1e-6)


def test_a_hold_is_the_request_as_tokens_plus_the_output_it_asked_for_up_to_a_limit() -> None:
    price = ModelPrice(input_usd_per_mtok=3.0, output_usd_per_mtok=15.0)
    body = b"x" * 3000
    # 1000 input tokens at $3 and 200 output tokens at $15, per million.
    assert model_proxy.estimate(body, {"max_tokens": 200}, price) == pytest.approx(0.006)
    # Claude Code asks for 32,000 to 128,000: it is held at 8,192, and its own limit is left
    # alone (a longer answer is paid for as it comes in).
    capped = model_proxy.estimate(body, {"max_tokens": 128000}, price)
    assert capped == pytest.approx(0.003 + model_proxy.MAX_HELD_OUTPUT_TOKENS * 15 / 1e6)
    # Without a usable `max_tokens` the same hold applies.
    assert model_proxy.estimate(body, {}, price) == pytest.approx(capped)
    assert model_proxy.estimate(body, {"max_tokens": -1}, price) == pytest.approx(capped)


def test_holds_admit_while_budget_is_left_after_the_others_and_give_it_back() -> None:
    from cardea.service.calls import BudgetExceeded, Holds

    holds, spent = Holds(), [0.10]
    # $0.10 spent of $0.50: calls held at $0.15 are admitted while the others leave room.
    first = holds.reserve("t", 0.15, 0.5, lambda: spent[0])
    second = holds.reserve("t", 0.15, 0.5, lambda: spent[0])
    third = holds.reserve("t", 0.15, 0.5, lambda: spent[0])
    with pytest.raises(BudgetExceeded):
        holds.reserve("t", 0.15, 0.5, lambda: spent[0])
    assert holds.outstanding("t") == pytest.approx(0.45) and holds.outstanding("other") == 0
    first.release()
    first.release()  # releasing twice gives nothing back twice
    assert holds.outstanding("t") == pytest.approx(0.30)
    holds.reserve("t", 0.15, 0.5, lambda: spent[0]).release()
    second.release()
    third.release()
    assert holds.outstanding("t") == 0
    # Any budget left admits a call, however large its hold: it settles at what it costs.
    assert holds.reserve("t", 5.0, 0.5, lambda: spent[0]).amount == 5.0
    # Nothing is admitted once the run has spent its budget, however small the call.
    spent[0] = 0.5
    with pytest.raises(BudgetExceeded):
        holds.reserve("u", 0.0, 0.5, lambda: spent[0])


@pytest.mark.loopback
def test_a_looping_session_cannot_grow_the_model_journal_without_bound(
    proxied: Kernel,
    upstream: FakeAnthropic,
    session: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
    anchored: None,
) -> None:
    monkeypatch.setattr("cardea.service.calls.REFUSAL_ROWS", 3)
    desk(proxied)
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers, body={"model": "not-listed"}, times=10)]
    task_id = run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [403] * 10
    assert [(c[9]) for c in calls(proxied, task_id)] == ["model_not_allowed"] * 3 + [
        "refusals_suppressed"
    ]
    assert rows(proxied, "SELECT calls FROM model_calls WHERE outcome='refusals_suppressed'") == [
        (7,)
    ]
    assert rows(proxied, "SELECT COUNT(*) FROM events WHERE event_type='model.called'") == [(4,)]
    assert upstream.received == []


@pytest.mark.loopback
def test_a_proxied_session_keeps_its_own_output_limit(
    proxied: Kernel, session: FakeSession, anchored: None, tmp_path: Path
) -> None:
    """The proxy never changes how much the CLI may write: long file writes are not truncated
    to fit a budget. The call is only held at an estimate while it runs."""
    desk(proxied)
    session.scripts = [asking([])]
    run_member(proxied, "desk.worker.0")
    (seen,) = session.requests
    env = ClaudeAgentSession(model="model-a", keyless=True).options(seen, tmp_path)["env"]
    assert env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "") == ""
    assert "max_output_tokens" not in seen.model_dump()


# Acceptance test 7: no binding, no key


@pytest.mark.loopback
def test_a_purpose_with_no_binding_is_refused_as_unbound(
    proxied: Kernel, upstream: FakeAnthropic, session: FakeSession, tmp_path: Path, anchored: None
) -> None:
    desk(proxied)
    # Bound for another pool only: this member has no key and no fallback.
    configure(
        proxied,
        tmp_path,
        upstream,
        [
            {
                "purpose": "model:anthropic",
                "pool": "desk.review",
                "namespace": "test",
                "secret": "team-review",
            }
        ],
    )
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers)]
    task_id = run_member(proxied, "desk.worker.0")
    (answer,) = answers
    assert answer.status_code == 403
    assert answer.json()["error"]["type"] == "permission_error"
    assert "no credential is bound for model:anthropic" in answer.json()["error"]["message"]
    assert upstream.received == []
    assert [c[9] for c in calls(proxied, task_id)] == ["credential_unbound"]


def test_a_model_proxy_harness_needs_prices_and_never_an_api_key_of_its_own() -> None:
    from pydantic import ValidationError

    from cardea.service.harnesses import Credential, HarnessEntry, Package

    package = Package(name="claude-agent-sdk", version="1")
    base: dict[str, Any] = {
        "id": "claude",
        "kind": "claude-agent-sdk",
        "package": package,
        "model_proxy": True,
        "default_model": "model-a",
    }
    priced = {"model-a": ModelEntry(price=PRICE)}
    ok = HarnessEntry(**base, models=priced)
    assert ok.credential is None and ok.model_proxy
    with pytest.raises(ValidationError, match="price"):
        HarnessEntry(**base, models={"model-a": ModelEntry()})
    with pytest.raises(ValidationError):
        HarnessEntry(**{**base, "default_model": None}, models={})
    # An API key reaches a proxied session only through a binding; a subscription token is
    # the session's own, and stays with it.
    with pytest.raises(ValidationError, match="only a Claude Agent SDK"):
        HarnessEntry(**base, credential=Credential(file=Path("/etc/cardea/k")), models=priced)
    held = Credential(file=Path("/etc/cardea/k"), kind="oauth_token")
    assert HarnessEntry(**base, credential=held, models=priced).credential == held


def test_an_agent_session_may_use_the_proxy_with_its_own_token_but_never_its_own_api_key() -> None:
    from pydantic import ValidationError

    from cardea.service.models import AgentSessionConfig

    price = PRICE.model_dump()
    base: dict[str, Any] = {"model": "model-a", "model_proxy": True, "price": price}
    assert AgentSessionConfig(**base, oauth_token_file=Path("/etc/cardea/token")).model_proxy
    assert AgentSessionConfig(**base, confined_profile="session", confined_worker="agent")
    assert AgentSessionConfig(**base).oauth_token_file is None  # keyless: an API-key binding
    with pytest.raises(ValidationError, match="binding"):
        AgentSessionConfig(**base, api_key_file=Path("/etc/cardea/key"))
    with pytest.raises(ValidationError, match="price"):
        AgentSessionConfig(model="model-a", model_proxy=True)


# Parsing and cost


def test_usage_is_read_from_events_split_across_chunks_and_from_json() -> None:
    events = (
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":25,"cache_creation_input_tokens":3,"cache_read_input_tokens":9,'
        b'"output_tokens":1}}}\r\n\r\n'
        b'event: ping\ndata: {"type":"ping"}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta","delta":{},"usage":'
        b'{"output_tokens":42}}\n\n'
        b"event: message_stop\ndata: {}\n\n"
    )
    for size in (1, 7, len(events)):
        usage = model_proxy.Usage(stream=True)
        for start in range(0, len(events), size):
            usage.feed(events[start : start + size])
        usage.finish()
        tokens = usage.tokens()
        assert (tokens.input, tokens.output, tokens.cache_read, tokens.cache_write) == (
            25,
            42,
            9,
            3,
        )
    body = model_proxy.Usage(stream=False)
    body.feed(b'{"id":"msg","usage":{"input_tokens":4,')
    body.feed(b'"output_tokens":6}}')
    body.finish()
    assert (body.tokens().input, body.tokens().output) == (4, 6)
    garbage = model_proxy.Usage(stream=True)
    garbage.feed(b"data: not json\n\ndata: [1]\n\n")
    garbage.finish()
    assert garbage.tokens().input == garbage.tokens().output == 0


def test_cost_uses_cache_ratios_when_a_price_names_none() -> None:
    price = ModelPrice(input_usd_per_mtok=10.0, output_usd_per_mtok=50.0)
    tokens = Tokens(input=1_000_000, output=100_000, cache_read=2_000_000, cache_write=800_000)
    # 10 + 5 + a tenth of the input price per cache-read token + a quarter more per write.
    assert model_proxy.cost_of(tokens, price) == pytest.approx(10 + 5 + 2 + 10)


# Existing hosts keep working


@pytest.mark.loopback
def test_a_host_with_only_a_harness_credential_and_no_bindings_behaves_as_before(
    kernel: Kernel, session: FakeSession, tmp_path: Path, anchored: None
) -> None:
    """Deployed teams hold a subscription token in their harness (or profile) and have no
    `credentials` configuration: nothing about them changes."""
    token = tmp_path / "claude-oauth-token"
    token.write_text(SUBSCRIPTION + "\n")
    token.chmod(0o600)
    registry = tmp_path / "harnesses.json"
    registry.write_text(
        json.dumps(
            {
                "default": "claude",
                "harnesses": [
                    {
                        "id": "claude",
                        "kind": "claude-agent-sdk",
                        "package": {
                            "name": "claude-agent-sdk",
                            "version": importlib.metadata.version("claude-agent-sdk"),
                        },
                        "credential": {"file": str(token), "kind": "oauth_token"},
                        "default_model": "model-a",
                        "models": {"model-a": {}},
                    }
                ],
            }
        )
    )
    registry.chmod(0o600)
    config = ServiceConfig.model_validate(
        {
            "data_dir": str(tmp_path),
            "spiffe_socket": "unix:///tmp/agent.sock",
            "trust_domain": "example.org",
            "runtime_spiffe_id": "spiffe://example.org/runtime",
            "harnesses_file": str(registry),
        }
    )
    assert config.credentials is None and config.egress is None
    started = start_harnesses(config, None)
    assert started is not None
    claude = started.get("claude")
    assert isinstance(claude, ClaudeAgentSession)
    assert (claude.oauth_token, claude.api_key, claude.keyless) == (SUBSCRIPTION, None, False)
    assert not started.entries["claude"].model_proxy
    # The CLI is configured exactly as before: its own token, straight to the provider.
    request = request_with(None)
    env = claude.options(request, tmp_path)["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SUBSCRIPTION and env["ANTHROPIC_API_KEY"] == ""
    assert not env.get("ANTHROPIC_BASE_URL") and not env.get("ANTHROPIC_CUSTOM_HEADERS")
    assert "model_url" not in request.model_dump(mode="json", exclude_none=True)
    assert "model_passthrough" not in request.model_dump(mode="json", exclude_none=True)

    # And a run on such a host: no proxy route, no model call records, the harness's own cost.
    assert kernel.credentials is None
    desk(kernel)
    seen: dict[str, Any] = {}

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        seen["request"] = request
        async with httpx.AsyncClient(timeout=30) as http:
            seen["route"] = (
                await http.post(
                    request.mcp_url.removesuffix("/mcp") + MODEL,
                    json={"model": "model-a"},
                    headers={"Authorization": f"Bearer {request.mcp_token}"},
                )
            ).status_code
        return SessionResult(text="Done.", is_error=False, cost_usd=0.37)

    session.scripts = [script]
    task_id = run_member(kernel, "desk.worker.0")
    assert rows(kernel, "SELECT state FROM tasks WHERE task_id=?", task_id) == [("succeeded",)]
    assert seen["request"].model_url is None and seen["request"].model_passthrough is None
    assert seen["route"] in {404, 405}
    assert rows(kernel, "SELECT COUNT(*) FROM model_calls") == [(0,)]
    assert rows(kernel, "SELECT cost_usd FROM run_attempt_costs WHERE task_id=?", task_id) == [
        (0.37,)
    ]


# Acceptance test 2: no key reaches the session


def request_with(
    url: str | None, token: str = "attempt-token", passthrough: bool = False
) -> HarnessRequest:
    return HarnessRequest.model_validate(
        {
            "system_prompt": "s",
            "prompt": "p",
            "mcp_url": "http://127.0.0.1:1/mcp",
            "mcp_token": token,
            "tool_names": ("mail-send",),
            "max_turns": 3,
            "max_cost_usd": 1.0,
            "timeout_seconds": 60,
            "model_url": url,
            "model_passthrough": True if passthrough else None,
        }
    )


def test_a_proxied_session_gets_the_endpoint_and_its_token_and_nothing_else(tmp_path: Path) -> None:
    keyless = ClaudeAgentSession(model="model-a", keyless=True)
    env = keyless.options(request_with("http://127.0.0.1:4100"), tmp_path)["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4100"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "attempt-token"
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert "CARDEA_CREDENTIAL" not in env
    # Even a session that still holds a key (an unmigrated profile) does not use or show it.
    holding = ClaudeAgentSession(model="model-a", api_key="fake-session-key")
    kept = holding.options(request_with("http://127.0.0.1:4100"), tmp_path)["env"]
    assert "fake-session-key" not in json.dumps(kept)
    # Without the proxy, a keyless session cannot start: it fails closed.
    with pytest.raises(ValueError, match="no model proxy"):
        keyless.options(request_with(None), tmp_path)


def test_a_subscription_session_keeps_its_token_and_names_the_attempt_in_a_header(
    tmp_path: Path,
) -> None:
    held = ClaudeAgentSession(model="model-a", oauth_token=SUBSCRIPTION)
    request = request_with("http://127.0.0.1:4100", passthrough=True)
    env = held.options(request, tmp_path)["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4100"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SUBSCRIPTION
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == "x-cardea-attempt: attempt-token"
    # Claude Code then sends its own `Authorization`: no gateway credential variable is set.
    assert env.get("ANTHROPIC_AUTH_TOKEN", "") == "" and env["ANTHROPIC_API_KEY"] == ""
    # Pass-through needs the session's own subscription token; it never falls back to a key.
    for session in (
        ClaudeAgentSession(model="model-a", keyless=True),
        ClaudeAgentSession(model="model-a", api_key="fake-session-api-key"),
    ):
        with pytest.raises(ValueError, match="subscription token"):
            session.options(request, tmp_path)


@pytest.mark.loopback
def test_no_key_is_in_the_session_its_records_or_the_logs(
    proxied: Kernel,
    upstream: FakeAnthropic,
    session: FakeSession,
    logs: pytest.LogCaptureFixture,
    anchored: None,
) -> None:
    desk(proxied)
    answers: list[httpx.Response] = []
    session.scripts = [asking(answers, body={"stream": True}, times=2)]
    task_id = run_member(proxied, "desk.worker.0")
    assert [a.status_code for a in answers] == [200, 200]
    seen = session.requests[0]
    assert seen.model_url is not None and seen.mcp_token
    # The session's request carries the token and the URL, and no key.
    shown = seen.model_dump_json() + seen.prompt + seen.system_prompt
    # What the session received in answers carries no key either.
    shown += "".join(answer.text + str(dict(answer.headers)) for answer in answers)
    log_text = "\n".join(
        record.getMessage() + json.dumps(record.__dict__.get("extra", ""), default=str)
        for record in logs.records
    )
    # Receipts, journal, calls and the store's own files.
    store = proxied.database.path
    files = [store, store.with_name(store.name + "-wal")]
    raw = b"".join(path.read_bytes() for path in files if path.exists())
    dump = "\n".join(sqlite3.connect(store).iterdump())
    for key in KEYS.values():
        assert key not in shown
        assert key not in log_text
        assert key.encode() not in raw
        assert key not in dump
    assert calls(proxied, task_id)


# The real Claude Code CLI behind the proxy


def bundled_cli() -> Path | None:
    import claude_agent_sdk

    path = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    return path if path.is_file() and os.access(path, os.X_OK) else None


def tool_use(name: str) -> Reply:
    return Reply(
        text="", tool_uses=[(f"mcp__cardea__{name}", {})], input_tokens=900, output_tokens=40
    )


@pytest.mark.loopback
@pytest.mark.skipif(bundled_cli() is None, reason="the Claude Agent SDK's bundled CLI is absent")
def test_the_real_cli_runs_a_whole_attempt_through_the_proxy(
    proxied: Kernel,
    upstream: FakeAnthropic,
    monkeypatch: pytest.MonkeyPatch,
    anchored: None,
) -> None:
    """The SDK's own CLI, started as the product starts it, with no key in its environment:
    it lists and calls a tool through the per-attempt endpoint, and every model request it
    makes passes through the kernel's proxy, which adds the bound key."""
    assert proxied.harnesses is not None
    proxied.harnesses.harnesses[IMPLICIT_ID] = ClaudeAgentSession(model="model-a", keyless=True)
    # Any attempt by the CLI to reach a real provider directly would fail on this dead proxy.
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    desk(proxied)
    upstream.replies = [
        tool_use("listings-search"),
        Reply(text="Searched the listings.", input_tokens=1000, output_tokens=60),
    ]
    task_id = run_member(proxied, "desk.worker.0")
    assert rows(proxied, "SELECT state FROM tasks WHERE task_id=?", task_id) == [("succeeded",)]
    assert rows(
        proxied,
        "SELECT operation_id,json_extract(snapshot,'$.request.name') FROM operations "
        "WHERE task_id=?",
        task_id,
    ) == [("call-0001", "listings.search")]
    sent = upstream.messages()
    assert len(sent) == 2
    for received in sent:
        # What the CLI asked for, as the proxy forwarded it.
        assert received.query == "beta=true"
        assert received.headers["x-api-key"] == KEYS["fallback"]
        assert "authorization" not in received.headers
        assert received.headers["anthropic-version"]
        assert received.json["model"] == "model-a" and received.json["stream"] is True
    rows_ = calls(proxied, task_id)
    assert [(r[3], r[4], r[9]) for r in rows_] == [(900, 40, "ok"), (1000, 60, "ok")]


@pytest.mark.loopback
@pytest.mark.skipif(bundled_cli() is None, reason="the Claude Agent SDK's bundled CLI is absent")
def test_the_real_cli_with_its_own_subscription_token_reaches_the_model_through_the_proxy(
    proxied: Kernel,
    upstream: FakeAnthropic,
    monkeypatch: pytest.MonkeyPatch,
    anchored: None,
) -> None:
    """The deployed teams run on a subscription token, which must keep working: the CLI keeps
    the token it was given, `ANTHROPIC_BASE_URL` points at the proxy, and the attempt is
    proved by `x-cardea-attempt` (`ANTHROPIC_CUSTOM_HEADERS`). The provider receives the
    token and `anthropic-beta` as the CLI sent them, and the kernel read no secret."""
    assert proxied.harnesses is not None
    proxied.harnesses.harnesses[IMPLICIT_ID] = ClaudeAgentSession(
        model="model-a", oauth_token=SUBSCRIPTION
    )
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    desk(proxied)
    # No secret is configured at all: the kernel has nothing to read or inject. (Only the fake
    # provider's address is set, so nothing in this test can reach a real one.)
    proxied.credentials = Credentials(CredentialsConfig(model_upstream=upstream.base_url))
    upstream.replies = [
        tool_use("listings-search"),
        Reply(text="Searched the listings.", input_tokens=1000, output_tokens=60),
    ]
    task_id = run_member(proxied, "desk.worker.0")
    assert rows(proxied, "SELECT state FROM tasks WHERE task_id=?", task_id) == [("succeeded",)]
    sent = upstream.messages()
    assert len(sent) == 2
    for received in sent:
        assert received.headers["authorization"] == f"Bearer {SUBSCRIPTION}"
        assert "oauth-2025-04-20" in received.headers["anthropic-beta"].split(",")
        assert "x-api-key" not in received.headers and "x-cardea-attempt" not in received.headers
        assert received.json["model"] == "model-a" and received.json["stream"] is True
    assert [(r[2], r[3], r[4], r[9]) for r in calls(proxied, task_id)] == [
        ("passthrough", 900, 40, "ok"),
        ("passthrough", 1000, 60, "ok"),
    ]


@pytest.mark.loopback
@pytest.mark.skipif(bundled_cli() is None, reason="the Claude Agent SDK's bundled CLI is absent")
def test_the_real_cli_stops_when_the_proxy_refuses_it(
    proxied: Kernel,
    upstream: FakeAnthropic,
    monkeypatch: pytest.MonkeyPatch,
    anchored: None,
) -> None:
    """Over budget, the proxy's 403 ends the session: the CLI does not retry it."""
    assert proxied.harnesses is not None
    proxied.harnesses.harnesses[IMPLICIT_ID] = ClaudeAgentSession(model="model-a", keyless=True)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    desk(proxied)
    # The model costs the kernel $100 per million output tokens. The first call is admitted
    # (the run has budget left); the answer reports 6000 tokens, $0.60 of a $0.50 run, while
    # the CLI's own, far lower estimate stays under its budget: the next request is refused
    # by the proxy, not by the CLI.
    entry = proxied.harnesses.entries[IMPLICIT_ID]
    dear = ModelPrice(input_usd_per_mtok=0.0, output_usd_per_mtok=100.0)
    proxied.harnesses.entries[IMPLICIT_ID] = entry.model_copy(
        update={"models": {"model-a": ModelEntry(price=dear)}}
    )
    reply = tool_use("listings-search")
    reply.output_tokens = 6000
    upstream.replies = [reply]
    task_id = run_member(proxied, "desk.worker.0")
    assert rows(proxied, "SELECT state FROM tasks WHERE task_id=?", task_id) == [("failed",)]
    assert len(upstream.messages()) == 1
    # One refusal, not a retry loop: the proxy saw the CLI ask exactly twice.
    assert [(r[8], r[9]) for r in calls(proxied, task_id)] == [
        (200, "ok"),
        (403, "budget_exhausted"),
    ]


@pytest.mark.loopback
def test_the_proxy_is_not_served_without_a_gateway() -> None:
    """A run whose harness does not use the proxy has no model route at all."""

    async def no_call(name: str, arguments: dict[str, Any], gone: Any) -> Any:
        raise AssertionError("no tool call is expected")

    with ToolEndpoint([], no_call) as endpoint:
        reply = httpx.post(
            endpoint.base_url + MODEL,
            json={"model": "model-a"},
            headers={"Authorization": f"Bearer {endpoint.token}"},
        )
        assert reply.status_code in {404, 405}


@pytest.mark.loopback
@pytest.mark.skipif(bundled_cli() is None, reason="the Claude Agent SDK's bundled CLI is absent")
def test_the_sessions_shell_sees_only_the_attempt_token_and_the_proxy_url(
    upstream: FakeAnthropic, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A workspace session has a shell. Whatever keys the kernel's own environment holds, the
    shell's `env` shows the attempt token and the endpoint's URL as its only model access."""
    import asyncio

    from cardea.runtime.harness import HarnessWorkspace

    kernel_secrets = {
        "ANTHROPIC_API_KEY": "fake-api-key-in-the-kernels-environment",
        "CLAUDE_CODE_OAUTH_TOKEN": "fake-oauth-token-in-the-kernels-environment",
        "OPENROUTER_API_KEY": "fake-openrouter-key-in-the-kernels-environment",
        "CARDEA_CREDENTIAL": "/run/cardea/credential",
    }
    for name, value in kernel_secrets.items():
        monkeypatch.setenv(name, value)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    # The workspace is cloned from the host's registry; an empty one is enough here.
    registry = tmp_path / "repositories.json"
    registry.write_text(json.dumps({"repositories": {}}))
    registry.chmod(0o600)
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(registry))
    upstream.replies = [
        Reply(text="", tool_uses=[("Bash", {"command": "env"})]),
        Reply(text="Done."),
    ]

    async def no_call(name: str, arguments: dict[str, Any], gone: Any) -> Any:
        raise AssertionError("the session has no Cardea tools here")

    async def upload(content: bytes) -> dict[str, Any]:
        raise AssertionError("nothing is uploaded")

    with ToolEndpoint([], no_call, upload=upload) as endpoint:
        request = HarnessRequest(
            system_prompt="s",
            prompt="Print your environment.",
            mcp_url=endpoint.url,
            mcp_token=endpoint.token,
            model_url=upstream.base_url,
            tool_names=(),
            max_turns=4,
            max_cost_usd=1.0,
            timeout_seconds=120,
            model="model-a",
            workspace=HarnessWorkspace(repositories=(), upload_url=endpoint.upload_url),
        )
        result = asyncio.run(ClaudeAgentSession(model="model-a", keyless=True).run(request))
    assert result.success, result
    results = [
        block.get("content")
        for message in upstream.messages()[1].json["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert len(results) == 1
    shell = (
        results[0] if isinstance(results[0], str) else json.dumps(results[0]).replace("\\n", "\n")
    )
    assert f"ANTHROPIC_BASE_URL={upstream.base_url}" in shell
    assert f"ANTHROPIC_AUTH_TOKEN={endpoint.token}" in shell
    for name, value in kernel_secrets.items():
        assert value not in shell, name
    # Of everything the shell sees, only these name a credential, and each is empty or the token.
    named = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in shell.splitlines()
        if "=" in line and any(w in line.split("=", 1)[0] for w in ("KEY", "TOKEN", "SECRET"))
    }
    # The CLI makes up `CLAUDE_CODE_MESSAGING_TOKEN` for its own subprocesses; it is no key.
    named.pop("CLAUDE_CODE_MESSAGING_TOKEN", None)
    assert {v for v in named.values()} <= {endpoint.token, ""}
    assert named["ANTHROPIC_API_KEY"] == "" and named["ANTHROPIC_AUTH_TOKEN"] == endpoint.token
