"""HTTP egress with key injection: `/http/<upstream>/<path>` on the tool endpoint (ADR-043).

An agent may call an HTTP API the host owner configured (`ServiceConfig.egress.upstreams`)
without holding its key. For every request the run first checks its live authority, including
the grant `http:<upstream>` under the live ceiling; the route then checks the method and path
against the upstream's rules and the body against its cap, adds the bound key in the
upstream's header, forwards, and records an `egress_calls` row with a journal event. The
session's own `authorization`, `cookie` and `x-api-key` headers are dropped, and the key is
removed from anything the upstream sends back. Content is not stored.

These calls are recorded and authority-checked, not reconciled: an agent that retries a `POST`
may repeat an effect, and an effect that needs idempotency belongs in an installed operation.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
from starlette.types import Receive, Scope, Send

from cardea.service.calls import EgressCall
from cardea.service.gateway import EGRESS, GatewayRefused, read_body, reply_json
from cardea.service.models import EgressUpstream

log = logging.getLogger(__name__)

# Never forwarded: the session's own credentials and what only the kernel's request sets.
BLOCKED = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-cardea-attempt",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "accept-encoding",
        "forwarded",
        "via",
        "origin",
        "referer",
        "x-real-ip",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)
RETURNED = (
    "content-type",
    "etag",
    "last-modified",
    "cache-control",
    "retry-after",
    "link",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
)
REDACTED = b"[redacted]"
# What may stay unescaped in the re-quoted remainder of a path (RFC 3986 `pchar` and `/`).
PATH_SAFE = "/:@!$&'()*+,;=-._~"


@dataclass(frozen=True)
class EgressAccess:
    secret: str
    key: str = field(repr=False)


# Checks the run's live authority and resolves the upstream's key; raises `GatewayRefused`.
Authorize = Callable[[str], EgressAccess]
# Writes a call's row; `refused` marks one of the kernel's own refusals, which are capped.
Record = Callable[[EgressCall, bool], None]


def clean_path(path: str) -> str | None:
    """A request path with no way to leave its prefix, or None. `path` is already percent-
    decoded, so an encoded dot segment shows as one; a `%` left after decoding was encoded
    twice and is refused too."""
    if path != "" and not path.startswith("/"):
        return None
    for segment in path.split("/")[1:]:
        if segment in {".", ".."} or "\\" in segment or "%" in segment:
            return None
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in segment):
            return None
    return path


def allowed(path: str, prefixes: tuple[str, ...]) -> bool:
    """Whether `path` is one of the prefixes or below one, on whole segments."""
    for prefix in prefixes:
        base = prefix.rstrip("/")
        if not base or path == base or path.startswith(base + "/"):
            return True
    return False


def target_url(base: str, rest: str, query: str) -> str:
    """The upstream URL: the host-owner's `base` and the cleaned, decoded remainder of the
    session's path, re-quoted. Nothing the session sent can name another authority."""
    url = base.rstrip("/") + quote(rest, safe=PATH_SAFE)
    return f"{url}?{query}" if query else url


def stays_on(target: str, base: str) -> bool:
    """Whether `target` is on the upstream's own origin and below its base path, with no
    userinfo: a last check before the key is attached to anything."""
    url, origin = httpx.URL(target), httpx.URL(base)
    below = origin.path.rstrip("/")
    return (
        (url.scheme, url.host, url.port) == (origin.scheme, origin.host, origin.port)
        and not url.userinfo
        and (not below or url.path == below or url.path.startswith(below + "/"))
    )


def scrubbed(data: bytes, key: str) -> bytes:
    """`data` without the key, should an upstream echo it."""
    return data.replace(key.encode(), REDACTED) if key else data


class EgressRoute:
    """The egress routes of one attempt."""

    def __init__(
        self,
        *,
        task_id: str,
        attempt: int,
        namespace: str,
        upstreams: dict[str, EgressUpstream],
        authorize: Authorize,
        record: Record,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.task_id, self.attempt, self.namespace = task_id, attempt, namespace
        self.upstreams, self.authorize, self.record = upstreams, authorize, record
        self.transport = transport

    async def _call(
        self,
        name: str,
        scope: Scope,
        path: str,
        *,
        status: int,
        outcome: str,
        sent: int,
        received: int,
        started: float,
        refused: bool = False,
    ) -> None:
        call = EgressCall(
            self.task_id,
            self.attempt,
            self.namespace,
            name,
            str(scope.get("method", "")),
            path[:512],
            status,
            outcome,
            sent,
            received,
            max(0, int((time.monotonic() - started) * 1000)),
        )
        try:
            # SQLite, off the event loop; shielded so a cancelled request still leaves its row.
            await asyncio.shield(asyncio.to_thread(self.record, call, refused))
        except Exception:
            log.exception("could not record an egress call", extra={"task_id": self.task_id})

    @staticmethod
    async def _refuse(send: Send, status: int, code: str, message: str) -> None:
        await reply_json(send, status, {"error": {"code": code, "message": message}})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = time.monotonic()
        path = str(scope["path"])
        name, found, rest = path[len(EGRESS) :].partition("/")
        rest = "/" + rest if found else ""
        spec = self.upstreams.get(name)
        if spec is None:
            await self._refuse(send, 404, "egress_denied", "no such upstream")
            return
        try:
            await self._serve(scope, receive, send, name, spec, rest, started)
        except GatewayRefused as denied:
            await self._call(
                name,
                scope,
                rest,
                status=denied.status,
                outcome=denied.code,
                sent=0,
                received=0,
                started=started,
                refused=True,
            )
            await self._refuse(send, denied.status, denied.code, denied.message)

    @staticmethod
    def check_route(scope: Scope, name: str) -> None:
        """The raw request path must spell the route the way it was decoded. A percent-encoded
        `/http/` or upstream name decodes to a name the checks accept, but would not be the one
        the session sent: the upstream segment is plain `[a-z0-9-]`, byte for byte."""
        raw = bytes(scope.get("raw_path") or str(scope["path"]).encode())
        head, _, _ = raw.partition(b"?")
        segment = head[len(EGRESS) :].partition(b"/")[0]
        if not head.startswith(EGRESS.encode()) or segment.decode("latin-1") != name:
            raise GatewayRefused("egress_denied", "the upstream is not named plainly")

    async def _serve(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        name: str,
        spec: EgressUpstream,
        rest: str,
        started: float,
    ) -> None:
        """One request to a known upstream; raises `GatewayRefused` before anything is sent."""
        method = str(scope.get("method", ""))
        self.check_route(scope, name)
        cleaned = clean_path(rest)
        if method not in spec.methods:
            raise GatewayRefused("egress_denied", f"{method} is not allowed on {name}")
        if cleaned is None or not allowed(cleaned, spec.paths):
            raise GatewayRefused("egress_denied", f"that path is not allowed on {name}")
        access = await asyncio.to_thread(self.authorize, name)
        body = await read_body(receive, spec.max_request_bytes)
        if body is None:
            raise GatewayRefused("egress_denied", "the request body is too large", 413)
        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.decode("latin-1").lower() not in BLOCKED
        }
        headers[spec.header] = spec.value.replace("{secret}", access.key)
        # Built from the host's base URL and the cleaned remainder only, then checked once
        # more before the key leaves: it goes to the upstream's own origin or nowhere.
        target = target_url(
            spec.base_url, cleaned, scope.get("query_string", b"").decode("latin-1")
        )
        if not stays_on(target, spec.base_url):
            raise GatewayRefused("egress_denied", f"that path is not allowed on {name}")
        status, outcome, received = 502, "upstream_unreachable", 0
        try:
            async with (
                httpx.AsyncClient(
                    timeout=spec.timeout_seconds, follow_redirects=False, transport=self.transport
                ) as client,
                client.stream(method, target, content=body or None, headers=headers) as response,
            ):
                status = response.status_code
                outcome = "ok" if status < 400 else "upstream_error"
                chunks: list[bytes] = []
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > spec.max_response_bytes:
                        raise GatewayRefused("egress_denied", "the response is too large", 502)
                    chunks.append(chunk)
                content = scrubbed(b"".join(chunks), access.key)
                returned = [
                    (key.encode(), scrubbed(response.headers[key].encode("latin-1"), access.key))
                    for key in response.headers
                    if key.lower() in RETURNED
                ]
        except httpx.HTTPError as error:
            log.warning(
                "egress upstream failed",
                extra={"task_id": self.task_id, "error": type(error).__name__},
            )
            raise GatewayRefused(
                "egress_unreachable", "the upstream could not be reached", 502
            ) from None
        await self._call(
            name,
            scope,
            rest,
            status=status,
            outcome=outcome,
            sent=len(body),
            received=received,
            started=started,
        )
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [*returned, (b"content-length", str(len(content)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": content})
