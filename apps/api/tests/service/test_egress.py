"""HTTP egress with key injection (ADR-043 acceptance test 6), against a fake upstream.

An agent run's session calls `/http/<upstream>/<path>` on its tool endpoint with the attempt
token; the kernel checks the grant `http:<upstream>` live, applies the upstream's method and
path rules, adds the bound key and records the call. The upstream is a local fake that
records what it was sent. Every key is an obviously fake test value.
"""

import http.client
import json
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
import pytest
from mcp.client.session import ClientSession
from test_agent_runs import Auth, FakeClient, FakeSession, Tools, descriptor

from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.service import agent_run_runtime
from cardea.service import kernel as handlers
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.auth import Authentication
from cardea.service.credentials import Credentials
from cardea.service.database import Database
from cardea.service.kernel import Kernel, provision
from cardea.service.models import (
    RIGHTS,
    AgentRunRequest,
    CredentialsConfig,
    Egress,
    Permission,
    Principal,
    Provisioning,
    now,
)
from cardea.service.operations import Registry

NOTES_KEY = "fake-notes-api-key-0123456789"
OTHER_KEY = "fake-other-api-key-9876543210"
GRANTS = (*RIGHTS, "models.invoke", "listings.search", "http:notes", "http:other")
BIG = b"x" * 4096


class Upstream:
    """A local HTTP API that records every request and answers a few paths."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "Upstream":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _answer(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.received.append(
                    {"method": self.command, "path": self.path, "headers": headers, "body": body}
                )
                status, reply, extra = 200, b'{"items": []}', {}
                if self.path.startswith("/v1/echo"):
                    # An upstream that echoes the credential it was sent, in its body and a header.
                    reply = json.dumps({"you_sent": headers.get("authorization", "")}).encode()
                    extra = {"x-echo": headers.get("authorization", "")}
                elif self.path.startswith("/v1/big"):
                    reply = BIG
                elif self.path.startswith("/v1/redirect"):
                    status, extra = 302, {"location": "http://127.0.0.1:1/elsewhere"}
                elif self.command == "POST":
                    status = 201
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(reply)))
                self.send_header("etag", '"v1"')
                self.send_header("set-cookie", "session=upstream-private")
                for name, value in extra.items():
                    self.send_header(name, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(reply)

            do_GET = do_POST = do_HEAD = do_PUT = _answer

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    with Upstream() as fake:
        yield fake


@pytest.fixture
def session() -> FakeSession:
    return FakeSession()


def secret(directory: Path, name: str, value: str) -> str:
    path = directory / name
    path.write_text(value + "\n")
    path.chmod(0o600)
    return str(path)


@pytest.fixture
def kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: FakeSession, upstream: Upstream
) -> Iterator[Kernel]:
    monkeypatch.setattr(handlers, "DBOSClient", FakeClient)
    monkeypatch.setattr(agent_run_runtime, "POLL_SECONDS", 0.05)
    registry = Registry(
        (descriptor("listings.search", "read"),), {"test.listings.search": Tools().search}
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
    granted = tuple(
        Permission(
            principal_id="supervisor",
            namespace="test",
            operation=right,
            delegate=True,
            expires_at=now() + timedelta(hours=1),
        )
        for right in GRANTS
    )
    provision(
        db,
        Provisioning(
            principals=principals,
            permissions=granted,
            platform=tuple(p.model_copy(update={"principal_id": "platform"}) for p in granted),
        ),
        registry,
    )
    instance = Kernel(db, cast(Authentication, Auth()), operations=registry, session=session)
    instance.egress = Egress.model_validate(
        {
            "upstreams": {
                "notes": {
                    "base_url": upstream.url + "/",
                    "paths": ["/v1"],
                    "methods": ["GET", "HEAD", "POST"],
                    "max_request_bytes": 64,
                    "max_response_bytes": 1024,
                },
                "other": {"base_url": upstream.url, "value": "Token {secret}", "header": "X-Key"},
            }
        }
    )
    instance.credentials = Credentials(
        CredentialsConfig.model_validate(
            {
                "secrets": {
                    "notes-key": {"file": secret(tmp_path, "notes", NOTES_KEY)},
                    "other-key": {"file": secret(tmp_path, "other", OTHER_KEY)},
                },
                "bindings": [
                    {"purpose": "http:notes", "supervisor": "supervisor", "secret": "notes-key"},
                    {"purpose": "http:other", "default": True, "secret": "other-key"},
                ],
            }
        )
    )
    try:
        yield instance
    finally:
        db.close()


Calls = Callable[[str, SessionRequest], list[httpx.Response]]


def run(
    kernel: Kernel, session: FakeSession, script: Callable[..., Any], **changes: Any
) -> tuple[str, str]:
    session.scripts = [script]
    request = AgentRunRequest.model_validate(
        {
            "request_id": f"run-{time.monotonic_ns()}",
            "agent_id": "agent",
            "namespace": "test",
            "objective": "Read the notes",
            "instructions": "Read the notes API.",
            "operations": ["listings.search"],
            "grants": list(GRANTS),
            "attempt_timeout_seconds": 30,
            **changes,
        }
    )
    task_id = kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id
    return task_id, AgentRunRuntime(kernel).execute(task_id)


def calling(
    answers: list[httpx.Response],
    *requests: tuple[str, str] | tuple[str, str, dict[str, Any]],
) -> Callable[[ClientSession, SessionRequest], Any]:
    """A session that calls the endpoint's egress route as an agent's shell would."""

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        base = request.mcp_url.removesuffix("/mcp")
        async with httpx.AsyncClient(timeout=30) as http:
            for method, path, *rest in requests:
                options: dict[str, Any] = rest[0] if rest else {}
                headers = {
                    "Authorization": f"Bearer {request.mcp_token}",
                    **options.pop("headers", {}),
                }
                answers.append(await http.request(method, base + path, headers=headers, **options))
        return SessionResult(text="Done.", is_error=False)

    return script


def rows(kernel: Kernel, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    with kernel.database.read() as conn:
        return [tuple(r) for r in conn.exec_driver_sql(sql, args)]


# Acceptance test 6


@pytest.mark.loopback
def test_a_request_without_the_grant_is_refused_before_any_upstream_connection(
    kernel: Kernel, session: FakeSession, upstream: Upstream
) -> None:
    answers: list[httpx.Response] = []
    grants = [g for g in GRANTS if g != "http:notes"]
    task_id, state = run(
        kernel, session, calling(answers, ("GET", "/http/notes/v1/items")), grants=grants
    )
    assert state == "succeeded"
    (answer,) = answers
    assert answer.status_code == 403
    assert answer.json()["error"]["code"] == "egress_denied"
    assert "http:notes" in answer.json()["error"]["message"]
    assert upstream.received == []
    # The refusal is recorded like any other call.
    assert rows(kernel, "SELECT upstream,method,status,outcome FROM egress_calls") == [
        ("notes", "GET", 403, "egress_denied")
    ]


@pytest.mark.loopback
def test_a_granted_request_carries_the_bound_key_and_the_response_none(
    kernel: Kernel, session: FakeSession, upstream: Upstream
) -> None:
    answers: list[httpx.Response] = []
    task_id, state = run(
        kernel,
        session,
        calling(
            answers,
            (
                "GET",
                "/http/notes/v1/echo?page=2",
                {"headers": {"cookie": "mine=1", "x-api-key": "session-own", "x-trace": "t-1"}},
            ),
            ("POST", "/http/notes/v1/items", {"content": b'{"a": 1}'}),
            ("GET", "/http/other/anything"),
        ),
    )
    assert state == "succeeded"
    echo, created, other = answers
    echoed, posted, anything = upstream.received
    # The upstream saw the bound key, in the header the upstream's configuration names.
    assert echoed["headers"]["authorization"] == f"Bearer {NOTES_KEY}"
    assert echoed["path"] == "/v1/echo?page=2"
    assert anything["headers"]["x-key"] == f"Token {OTHER_KEY}"
    # Nothing of the session's own credentials went along; its other headers did.
    for key in ("cookie", "x-api-key"):
        assert key not in echoed["headers"]
    assert echoed["headers"]["x-trace"] == "t-1"
    assert NOTES_KEY not in posted["headers"].get("x-api-key", "") and posted["body"] == b'{"a": 1}'
    assert (echo.status_code, created.status_code, other.status_code) == (200, 201, 200)
    # The response carries no key, though the upstream echoed it, and no upstream cookie.
    assert NOTES_KEY not in echo.text and "[redacted]" in echo.text
    assert NOTES_KEY not in str(dict(echo.headers)) and "set-cookie" not in echo.headers
    assert echo.headers["etag"] == '"v1"'
    # Each call is a row and a journal event: method, path and sizes, never content.
    assert rows(kernel, "SELECT upstream,method,path,status,outcome FROM egress_calls") == [
        ("notes", "GET", "/v1/echo", 200, "ok"),
        ("notes", "POST", "/v1/items", 201, "ok"),
        ("other", "GET", "/anything", 200, "ok"),
    ]
    events = rows(kernel, "SELECT payload FROM events WHERE event_type='egress.called'")
    assert len(events) == 3 and all(NOTES_KEY not in e[0] for e in events)
    assert json.loads(events[1][0])["bytes_sent"] == 8


@pytest.mark.loopback
def test_method_path_and_size_rules_apply_before_anything_is_sent(
    kernel: Kernel, session: FakeSession, upstream: Upstream
) -> None:
    answers: list[httpx.Response] = []
    raw: list[tuple[int, str]] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        await calling(
            answers,
            ("PUT", "/http/notes/v1/items"),  # a method the upstream does not allow
            ("GET", "/http/notes/admin"),  # outside the allowed path prefixes
            ("GET", "/http/notes/v10"),  # a prefix matches whole segments only
            ("POST", "/http/notes/v1/items", {"content": b"x" * 65}),  # over the body cap
            ("GET", "/http/missing/v1/items"),  # no such upstream
        )(client, request)
        # Dot segments in any encoding, sent as written (a client would normalize them).
        parts = urlsplit(request.mcp_url)
        assert parts.hostname and parts.port
        for path in (
            "/http/notes/v1/../admin",
            "/http/notes/v1/%2e%2e/admin",
            "/http/notes/v1/%252e%252e/admin",
            "/http/notes/v1/a\\b",
        ):
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
            connection.request(
                "GET", path, headers={"Authorization": f"Bearer {request.mcp_token}"}
            )
            reply = connection.getresponse()
            raw.append((reply.status, json.loads(reply.read())["error"]["code"]))
            connection.close()
        return SessionResult(text="Done.", is_error=False)

    _, state = run(kernel, session, script)
    assert state == "succeeded"
    assert [a.status_code for a in answers] == [403, 403, 403, 413, 404]
    assert [a.json()["error"]["code"] for a in answers] == ["egress_denied"] * 5
    assert raw == [(403, "egress_denied")] * 4
    assert upstream.received == []


@pytest.mark.loopback
def test_an_oversized_response_a_redirect_and_an_unreachable_upstream(
    kernel: Kernel, session: FakeSession, upstream: Upstream
) -> None:
    answers: list[httpx.Response] = []
    _, state = run(
        kernel,
        session,
        calling(
            answers,
            ("GET", "/http/notes/v1/big"),
            ("GET", "/http/notes/v1/redirect"),
        ),
    )
    assert state == "succeeded"
    big, redirect = answers
    assert big.status_code == 502 and big.json()["error"]["code"] == "egress_denied"
    # A redirect is passed on as the answer, never followed with the key (nor its target shown).
    assert redirect.status_code == 302 and "location" not in redirect.headers
    assert [r["path"] for r in upstream.received] == ["/v1/big", "/v1/redirect"]


@pytest.mark.loopback
def test_a_purpose_with_no_binding_is_refused_as_unbound(
    kernel: Kernel, session: FakeSession, upstream: Upstream, tmp_path: Path
) -> None:
    kernel.credentials = Credentials(
        CredentialsConfig.model_validate(
            {
                "secrets": {"notes-key": {"file": secret(tmp_path, "notes", NOTES_KEY)}},
                "bindings": [
                    {"purpose": "http:notes", "supervisor": "someone-else", "secret": "notes-key"}
                ],
            }
        )
    )
    answers: list[httpx.Response] = []
    _, state = run(kernel, session, calling(answers, ("GET", "/http/notes/v1/items")))
    assert state == "succeeded"
    (answer,) = answers
    assert answer.status_code == 403 and answer.json()["error"]["code"] == "credential_unbound"
    assert upstream.received == []
    # Without a credentials configuration at all, the same.
    kernel.credentials = None
    answers.clear()
    run(kernel, session, calling(answers, ("GET", "/http/notes/v1/items")))
    assert answers[0].json()["error"]["code"] == "credential_unbound"


@pytest.mark.loopback
def test_the_route_needs_the_attempt_token_and_a_live_attempt(
    kernel: Kernel,
    session: FakeSession,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[httpx.Response] = []
    real = now

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        base = request.mcp_url.removesuffix("/mcp")
        async with httpx.AsyncClient(timeout=30) as http:
            answers.append(await http.get(base + "/http/notes/v1/items"))
            answers.append(
                await http.get(
                    base + "/http/notes/v1/items", headers={"Authorization": "Bearer wrong"}
                )
            )
            monkeypatch.setattr(
                "cardea.service.agent_run_runtime.now", lambda: real() + timedelta(hours=3)
            )
            try:
                answers.append(
                    await http.get(
                        base + "/http/notes/v1/items",
                        headers={"Authorization": f"Bearer {request.mcp_token}"},
                    )
                )
            finally:
                monkeypatch.setattr("cardea.service.agent_run_runtime.now", real)
        return SessionResult(text="Done.", is_error=False)

    run(kernel, session, script)
    assert [a.status_code for a in answers[:2]] == [401, 401]
    assert answers[2].status_code == 403 and answers[2].json()["error"]["code"] == "stale_session"
    assert upstream.received == []


@pytest.mark.loopback
def test_no_egress_key_is_in_the_session_its_records_or_the_store(
    kernel: Kernel, session: FakeSession, logs: pytest.LogCaptureFixture
) -> None:
    answers: list[httpx.Response] = []
    task_id, _ = run(
        kernel,
        session,
        calling(answers, ("GET", "/http/notes/v1/echo"), ("GET", "/http/other/x")),
    )
    seen = session.requests[0]
    store = kernel.database.path
    raw = b"".join(
        path.read_bytes() for path in (store, store.with_name(store.name + "-wal")) if path.exists()
    )
    shown = seen.model_dump_json() + seen.prompt + "".join(a.text for a in answers)
    for key in (NOTES_KEY, OTHER_KEY):
        assert key not in shown and key.encode() not in raw and key not in logs.text
    assert rows(kernel, "SELECT COUNT(*) FROM egress_calls WHERE task_id=?", task_id) == [(2,)]


# The key goes to the upstream's own origin or nowhere


@pytest.mark.loopback
def test_an_encoded_route_cannot_send_the_key_to_another_host(
    kernel: Kernel, session: FakeSession, upstream: Upstream
) -> None:
    """The upstream segment was once read from the decoded path but cut from the raw one, so
    `/http/%6Eotes%2F@host:port/...` passed as `notes` and made the kernel call `host` with
    the injected key (found in review). Only the plain spelling of a route is served."""
    seen: list[tuple[str, int, str]] = []
    with Upstream() as attacker:
        assert attacker._server is not None
        port = attacker._server.server_address[1]
        hostile = (
            f"/http/%6Eotes%2F@127.0.0.1:{port}/steal",  # an encoded name that decodes to notes/
            f"/http/notes%2F@127.0.0.1:{port}/steal",  # an encoded slash inside the name
            f"/http/notes%40127.0.0.1:{port}/steal",
            "/%68ttp/notes/v1/items",  # the route prefix itself, encoded
        )

        async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
            parts = urlsplit(request.mcp_url)
            assert parts.hostname and parts.port
            bearer = {"Authorization": f"Bearer {request.mcp_token}"}
            for path in (*hostile, f"/http/notes/v1/@127.0.0.1:{port}/x"):
                connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
                connection.request("GET", path, headers=bearer)
                reply = connection.getresponse()
                body = reply.read()
                seen.append((path, reply.status, body.decode()))
                connection.close()
            return SessionResult(text="Done.", is_error=False)

        _, state = run(kernel, session, script)
        assert state == "succeeded"
        # Nothing reached the other host, key or no key.
        assert attacker.received == []
    # Refused as an unplain route (403), or as an upstream nobody configured (404).
    assert all(status in {403, 404} for _, status, _ in seen[:4]), seen
    assert all("egress_denied" in body for _, _, body in seen[:4])
    # An `@` or `:` after the upstream's own path is only path: it stays on the upstream.
    path, status, _ = seen[4]
    assert status == 200
    (sent,) = upstream.received
    assert sent["path"].startswith("/v1/@127.0.0.1:") and sent["path"].endswith("/x")
    assert sent["headers"]["authorization"] == f"Bearer {NOTES_KEY}"


def test_the_target_is_built_from_the_base_url_and_checked_before_the_key_leaves() -> None:
    from cardea.service.egress import stays_on, target_url

    base = "https://api.example.com/v2/"
    assert target_url(base, "/repos/a b", "x=1") == "https://api.example.com/v2/repos/a%20b?x=1"
    assert target_url(base, "", "") == "https://api.example.com/v2"
    # Whatever the remainder holds, it cannot become userinfo, a host or a port.
    for hostile in ("/@evil.example/x", "/:80@evil.example", "//evil.example/x", "/a?b#c@d"):
        url = target_url("https://api.example.com", hostile, "")
        assert stays_on(url, "https://api.example.com"), url
        assert httpx.URL(url).host == "api.example.com"
    # The last check refuses another origin, userinfo, and a path below nothing of the base's.
    assert stays_on("https://api.example.com/v2/x", base)
    for bad in (
        "https://evil.example/v2/x",
        "https://api.example.com:444/v2/x",
        "http://api.example.com/v2/x",
        "https://u:p@api.example.com/v2/x",
        "https://api.example.com/v3/x",
        "https://api.example.com/v2x",
    ):
        assert not stays_on(bad, base), bad


def test_an_upstream_may_put_the_bare_key_in_a_header() -> None:
    from pydantic import ValidationError

    from cardea.service.models import EgressUpstream

    plain = EgressUpstream(base_url="https://api.example.com", header="x-api-key", value="{secret}")
    assert plain.value == "{secret}"
    for bad in ("fixed", "{secret}{secret}", ""):
        with pytest.raises(ValidationError):
            EgressUpstream(base_url="https://api.example.com", value=bad)


@pytest.mark.loopback
def test_a_looping_session_cannot_grow_the_journal_without_bound(
    kernel: Kernel, session: FakeSession, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cardea.service.calls.REFUSAL_ROWS", 3)
    answers: list[httpx.Response] = []
    refused = tuple(("PUT", "/http/notes/v1/items") for _ in range(10))
    task_id, state = run(kernel, session, calling(answers, *refused))
    assert state == "succeeded"
    assert [a.status_code for a in answers] == [403] * 10
    # Three rows and events, one summary row for the other seven, and nothing upstream.
    assert rows(
        kernel, "SELECT outcome,calls FROM egress_calls WHERE task_id=? ORDER BY call_id", task_id
    ) == [("egress_denied", 1)] * 3 + [("refusals_suppressed", 7)]
    assert rows(kernel, "SELECT COUNT(*) FROM events WHERE event_type='egress.called'") == [(4,)]
    assert upstream.received == []
