"""The kernel's own routes on the per-attempt tool endpoint (ADR-043).

`Gateway` wraps the endpoint's app (behind its bearer check) and serves the model proxy
(`POST /v1/messages`, `POST /v1/messages/count_tokens`) and the HTTP egress route
(`/http/<upstream>/<path>`). Everything else, and either route when it is not configured for
the run, reaches the MCP app unchanged. The routes themselves live in `model_proxy` and
`egress`; this module holds the routing and the small ASGI helpers they share.
"""

import asyncio
import hmac
import json
from collections.abc import Callable
from typing import Any, Literal

from starlette.types import ASGIApp, Receive, Scope, Send

MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"
EGRESS = "/http/"
# Claude Code's best-effort connection-warming probe of a Messages-format gateway.
HELLO = "/api/hello"


class GatewayRefused(Exception):
    """The run may not make this call now; nothing was sent upstream. `code` is the error
    code recorded and shown to the session, `status` the HTTP status answered."""

    def __init__(self, code: str, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


async def reply_json(
    send: Send, status: int, document: dict[str, Any], extra: dict[str, str] | None = None
) -> None:
    payload = json.dumps(document).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *((k.encode(), v.encode()) for k, v in (extra or {}).items()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def read_body(receive: Receive, limit: int) -> bytes | None:
    """The request body, or None when it exceeds `limit` (or the client went away)."""
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


async def watch_disconnect(receive: Receive, gone: asyncio.Event) -> None:
    """Set `gone` once the client closes the connection (the body is already read)."""
    while (await receive())["type"] != "http.disconnect":
        pass
    gone.set()


def header(scope: Scope, name: str) -> str:
    """One request header's value (the first), decoded as latin-1; empty when absent."""
    wanted = name.lower().encode()
    for key, value in scope.get("headers", []):
        if key == wanted:
            return str(value.decode("latin-1"))
    return ""


# How a session proves its attempt to the kernel's routes (ADR-043). An API-key session sends
# the attempt token as its bearer; a subscription session keeps its own `Authorization` and
# sends the token in this header, set through `ANTHROPIC_CUSTOM_HEADERS`.
ATTEMPT_HEADER = "x-cardea-attempt"


def attempt_credential(scope: Scope, token: str) -> Literal["bearer", "header"] | None:
    """How the request proved this attempt, or None. Compared in constant time."""
    supplied = header(scope, ATTEMPT_HEADER)
    if supplied and hmac.compare_digest(supplied.encode(), token.encode()):
        return "header"
    bearer = header(scope, "authorization")
    if bearer and hmac.compare_digest(bearer.encode(), f"Bearer {token}".encode()):
        return "bearer"
    return None


class Gateway:
    """Serves the kernel's own routes in front of the endpoint's bearer-checked app. It
    authenticates its two routes itself: the model route takes either proof, and answers a
    session's `HEAD /api/hello` warm-up (Claude Code's best-effort connection probe)."""

    def __init__(
        self,
        app: ASGIApp,
        token: str,
        model: Callable[[str], ASGIApp] | None = None,
        egress: ASGIApp | None = None,
    ) -> None:
        self.app, self.token, self.model, self.egress = app, token, model, egress

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            if self.model is not None and path in {MESSAGES, COUNT_TOKENS}:
                proof = attempt_credential(scope, self.token)
                if proof is None:
                    await reply_json(
                        send,
                        401,
                        {
                            "type": "error",
                            "error": {
                                "type": "authentication_error",
                                "message": "cardea: the attempt's token is required",
                            },
                        },
                        {"x-should-retry": "false"},
                    )
                    return
                await self.model(proof)(scope, receive, send)
                return
            if self.model is not None and path == HELLO and scope.get("method") == "HEAD":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            if self.egress is not None and path.startswith(EGRESS):
                if attempt_credential(scope, self.token) is None:
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return
                await self.egress(scope, receive, send)
                return
        await self.app(scope, receive, send)
