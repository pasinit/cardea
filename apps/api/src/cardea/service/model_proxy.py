"""The model proxy: a session's only route to the model API (ADR-043 decision 3).

A session started in proxy mode reaches the model only through its per-attempt endpoint. For
each `POST /v1/messages` (and `/count_tokens`) the proxy:

1. authenticates the attempt (the gateway checks the token) and asks the run for its live
   authority: the attempt's lease, the `models.invoke` right and the harness grant under the
   live ceiling, the model's price, the binding and the run's remaining budget. Any refusal
   answers `403` with an Anthropic-shaped body and `x-should-retry: false`, so the harness
   stops rather than retries, and sends nothing upstream;
2. forwards the body and every request header unchanged (`anthropic-version` and
   `anthropic-beta` included, never allowlisted by value), with these two differences:
   - an API-key session (the attempt token is its bearer) has no key: the proxy drops the
     bearer and adds the bound key as `x-api-key`;
   - a subscription session (the token is in `x-cardea-attempt`) keeps its own `Authorization`
     and `anthropic-beta`, which are forwarded as they came: Anthropic's terms bar the
     kernel from collecting, storing or intermediating subscription credentials, so it never
     reads or injects one, it only meters and enforces the budget;
3. streams the response back unchanged, SSE `ping` events included, while reading `usage`
   from the JSON body or from the `message_start` and `message_delta` events;
4. records one `model_calls` row, whose cost is the tokens at the model's configured price.

A call in flight when the budget runs out completes; the overshoot is one call. The
provider's invoice is the truth; the proxy's cost is an estimate from tokens.
"""

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from starlette.types import Receive, Scope, Send

from cardea.service.calls import Hold, ModelCall, Tokens
from cardea.service.gateway import (
    COUNT_TOKENS,
    GatewayRefused,
    read_body,
    reply_json,
    watch_disconnect,
)
from cardea.service.models import ModelPrice

log = logging.getLogger(__name__)

# The Messages API accepts at most 32 MB.
MAX_REQUEST_BYTES = 32 * 1048576
# What is read of a response to find `usage`: a JSON body, or one server-sent event.
MAX_PARSED_BYTES = 8 * 1048576
DEFAULT_VERSION = "2023-06-01"
# The output a call is assumed to produce, for the hold against the run's budget: its
# `max_tokens`, but at most this. Claude Code asks for 32,000 to 128,000 by default, and the
# session's own output limit is left alone; a longer answer is paid for as it comes in.
MAX_HELD_OUTPUT_TOKENS = 8192
# Request bytes per token, to estimate a call's input before the provider counts it.
BYTES_PER_TOKEN = 3
DEFAULT_MODEL_UPSTREAM = "https://api.anthropic.com"
# The `secret` a pass-through call records: the session's own token, which the kernel never
# reads, stores or injects.
PASSTHROUGH = "passthrough"
# Claude Code's header lists are open and grow with its releases (`anthropic-*`,
# `x-claude-code-*`), so everything is forwarded except what only this hop may set: the
# session's own credentials and the attempt proof (`authorization` is the subscription
# token in pass-through mode, and is kept then), and connection-level headers.
NOT_FORWARDED = frozenset(
    {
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
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-cardea-attempt",
        "forwarded",
        "via",
        "x-real-ip",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)
# Not returned to the session: connection-level headers, cookies, and which account paid.
NOT_RETURNED = frozenset(
    {
        "content-length",
        "content-encoding",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "set-cookie",
        "anthropic-organization-id",
    }
)
# Our own refusals are final: Claude Code must not retry them.
FINAL = {"x-should-retry": "false"}
TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)


@dataclass(frozen=True)
class ModelAccess:
    """What one call may use: the bound secret's name, the model's price and, for an API key,
    its value. A subscription call has no key: the session sends its own."""

    secret: str
    price: ModelPrice
    key: str | None = field(default=None, repr=False)


# Checks the run's live authority and budget for a call naming `model`, given whether the
# session proved its attempt by header (a subscription session) or as a bearer; raises
# `GatewayRefused`.
Authorize = Callable[[str, bool], ModelAccess]
# Admits a call while the run has budget left after what calls in flight hold, holding the
# call's estimate until it is settled; raises `GatewayRefused` (`budget_exhausted`) if not.
Reserve = Callable[[float], Hold]
# Writes a call's row; `refused` marks one of the kernel's own refusals, which are capped.
Record = Callable[[ModelCall, bool], None]


def cost_of(tokens: Tokens, price: ModelPrice) -> float:
    """The tokens at the model's price (USD per million tokens), to a hundred-millionth."""
    return round(
        (
            tokens.input * price.input_usd_per_mtok
            + tokens.output * price.output_usd_per_mtok
            + tokens.cache_read * price.cache_read
            + tokens.cache_write * price.cache_write
        )
        / 1_000_000,
        8,
    )


def estimate(body: bytes, document: dict[str, Any], price: ModelPrice) -> float:
    """What one call is held at before the provider answers: the request's bytes as tokens at
    the input price, plus its `max_tokens` (at most `MAX_HELD_OUTPUT_TOKENS`) at the output
    price. An estimate, not a bound: the call settles at what the provider reports."""
    limit = document.get("max_tokens")
    asked = limit if type(limit) is int and limit > 0 else MAX_HELD_OUTPUT_TOKENS
    tokens = Tokens(
        input=math.ceil(len(body) / BYTES_PER_TOKEN), output=min(asked, MAX_HELD_OUTPUT_TOKENS)
    )
    return cost_of(tokens, price)


class Usage:
    """The tokens a response reports, read as its bytes pass.

    A JSON body carries `usage` at its top level. A server-sent stream reports input and cache
    tokens in `message_start` and the output total in `message_delta`; the latest value of each
    field wins. Bytes that are neither are ignored: the tokens then stay zero.
    """

    FIELDS = (
        ("input", "input_tokens"),
        ("cache_write", "cache_creation_input_tokens"),
        ("cache_read", "cache_read_input_tokens"),
        ("output", "output_tokens"),
    )

    def __init__(self, stream: bool) -> None:
        self.stream = stream
        self.values = dict.fromkeys((name for name, _ in self.FIELDS), 0)
        self._buffer = bytearray()
        # Whether the final totals arrived: the last `message_delta` of a stream, or a JSON
        # body's `usage`. A stream that ends before them has reported only its beginning.
        self.complete = False

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        if not self.stream:
            if len(self._buffer) > MAX_PARSED_BYTES:
                self._buffer.clear()
            return
        # Events end at a blank line; the buffer keeps only the unfinished one.
        text = self._buffer.replace(b"\r\n", b"\n")
        while (end := text.find(b"\n\n")) >= 0:
            self._event(bytes(text[:end]))
            text = text[end + 2 :]
        self._buffer = bytearray(text if len(text) <= MAX_PARSED_BYTES else b"")

    def finish(self) -> None:
        if self.stream:
            if self._buffer:
                self._event(bytes(self._buffer))
        elif self._buffer:
            document = self._load(bytes(self._buffer))
            self._usage(document)
            usage = document.get("usage") if isinstance(document, dict) else None
            self.complete = (
                isinstance(usage, dict)
                and type(usage.get("input_tokens")) is int
                and type(usage.get("output_tokens")) is int
            )
        self._buffer.clear()

    def _event(self, raw: bytes) -> None:
        data = b"".join(line[5:].lstrip() for line in raw.split(b"\n") if line.startswith(b"data:"))
        document = self._load(data)
        if not isinstance(document, dict):
            return
        if document.get("type") == "message_start":
            message = document.get("message")
            self._usage(message if isinstance(message, dict) else None)
        elif document.get("type") == "message_delta":
            self._usage(document)
            usage = document.get("usage")
            self.complete = isinstance(usage, dict) and type(usage.get("output_tokens")) is int

    @staticmethod
    def _load(data: bytes) -> Any:
        try:
            return json.loads(data)
        except ValueError:
            return None

    def _usage(self, document: Any) -> None:
        usage = document.get("usage") if isinstance(document, dict) else None
        if not isinstance(usage, dict):
            return
        for name, key in self.FIELDS:
            value = usage.get(key)
            if type(value) is int and value >= 0:
                self.values[name] = value

    def tokens(self) -> Tokens:
        return Tokens(**self.values)


def anthropic_error(kind: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": f"cardea: {message}"}}


class ModelRoute:
    """The two model routes of one attempt. `upstream` is the provider's base URL."""

    def __init__(
        self,
        *,
        task_id: str,
        attempt: int,
        namespace: str,
        upstream: str,
        authorize: Authorize,
        reserve: Reserve,
        record: Record,
        passthrough: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.task_id, self.attempt, self.namespace = task_id, attempt, namespace
        self.upstream = upstream.rstrip("/")
        self.authorize, self.reserve, self.record = authorize, reserve, record
        self.transport = transport
        # The session proved the attempt by header and holds its own subscription token.
        self.passthrough = passthrough

    async def _settle(
        self,
        endpoint: str,
        model: str,
        *,
        secret: str,
        tokens: Tokens,
        cost: float | None,
        status: int,
        outcome: str,
        started: float,
        hold: Hold | None = None,
        refused: bool = False,
    ) -> None:
        """Write the call's row and only then release its hold, so the budget never sees the
        money as neither held nor spent. SQLite runs in a thread, shielded: a request that
        is cancelled (a session that went away) still leaves its row and frees its hold."""
        call = ModelCall(
            self.task_id,
            self.attempt,
            self.namespace,
            endpoint,
            model,
            secret,
            tokens,
            cost,
            status,
            outcome,
            max(0, int((time.monotonic() - started) * 1000)),
        )

        def write() -> None:
            try:
                self.record(call, refused)
            finally:
                if hold is not None:
                    hold.release()

        try:
            await asyncio.shield(asyncio.to_thread(write))
        except Exception:  # the response is already on its way; the loss is logged
            log.exception("could not record a model call", extra={"task_id": self.task_id})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = time.monotonic()
        path = str(scope["path"])
        endpoint = "count_tokens" if path == COUNT_TOKENS else "messages"
        if scope.get("method") != "POST":
            await reply_json(
                send, 405, anthropic_error("invalid_request_error", "method not allowed")
            )
            return
        body = await read_body(receive, MAX_REQUEST_BYTES)
        if body is None:
            await reply_json(
                send, 413, anthropic_error("request_too_large", "request is too large")
            )
            return
        try:
            document = json.loads(body)
        except ValueError:
            document = None
        model = document.get("model") if isinstance(document, dict) else None
        if not isinstance(model, str) or not 0 < len(model) <= 128 or not model.isprintable():
            await reply_json(
                send,
                400,
                anthropic_error("invalid_request_error", "the request names no valid model"),
            )
            return
        assert isinstance(document, dict)
        secret = ""
        try:
            access = await asyncio.to_thread(self.authorize, model, self.passthrough)
            secret = access.secret
            # Counting tokens costs nothing; a message is held at an estimate of its cost while
            # it is in flight, so calls running together cannot all pass one budget check.
            held = estimate(body, document, access.price) if endpoint == "messages" else 0.0
            hold = await asyncio.to_thread(self.reserve, held)
        except GatewayRefused as refused:
            await self._settle(
                endpoint,
                model,
                secret=secret,
                tokens=Tokens(),
                cost=0.0,
                status=refused.status,
                outcome=refused.code,
                started=started,
                refused=True,
            )
            await reply_json(
                send, refused.status, anthropic_error("permission_error", refused.message), FINAL
            )
            return
        await self._forward(
            scope, receive, send, body, document, endpoint, model, access, hold, started
        )

    async def _forward(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        body: bytes,
        document: dict[str, Any],
        endpoint: str,
        model: str,
        access: ModelAccess,
        hold: Hold,
        started: float,
    ) -> None:
        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.decode("latin-1").lower() not in NOT_FORWARDED
        }
        if not self.passthrough:
            # The attempt token was this session's bearer, never a credential for the provider.
            # (A subscription session's own `Authorization` is kept: it is forwarded as sent.)
            headers.pop("authorization", None)
            assert access.key is not None
            headers["x-api-key"] = access.key
        headers.setdefault("anthropic-version", DEFAULT_VERSION)
        headers["accept-encoding"] = "identity"
        query = scope.get("query_string", b"").decode("latin-1")
        url = self.upstream + str(scope["path"]) + (f"?{query}" if query else "")
        usage = Usage(stream=document.get("stream") is True)
        status, outcome = 502, "upstream_unreachable"
        settled = False
        gone = asyncio.Event()
        watcher = asyncio.ensure_future(watch_disconnect(receive, gone))
        try:
            async with (
                httpx.AsyncClient(
                    timeout=TIMEOUT, follow_redirects=False, transport=self.transport
                ) as client,
                client.stream("POST", url, content=body, headers=headers) as response,
            ):
                status = response.status_code
                outcome = "ok" if status < 400 else "upstream_error"
                usage.stream = "text/event-stream" in response.headers.get("content-type", "")
                await send(
                    {
                        "type": "http.response.start",
                        "status": status,
                        "headers": [
                            (name.encode(), value.encode("latin-1"))
                            for name, value in response.headers.items()
                            if name.lower() not in NOT_RETURNED
                        ],
                    }
                )
                async for chunk in response.aiter_bytes():
                    usage.feed(chunk)
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                    if gone.is_set():
                        outcome = "interrupted"
                        break
                else:
                    # Settle before the response ends: a session that sends its next request
                    # as soon as this one completes must find this call spent, not held.
                    settled = True
                    await self._finish(
                        endpoint, model, access, hold, usage, status, outcome, started
                    )
                    await send({"type": "http.response.body", "body": b""})
        except httpx.HTTPError as error:
            log.warning(
                "model upstream failed",
                extra={"task_id": self.task_id, "error": type(error).__name__},
            )
            if status == 502 and outcome == "upstream_unreachable":
                await reply_json(
                    send,
                    502,
                    anthropic_error("api_error", "the model provider could not be reached"),
                )
            else:
                # The provider cut the response short: what it billed is unknown.
                outcome = "upstream_cut"
        finally:
            watcher.cancel()
            if not settled:
                await self._finish(endpoint, model, access, hold, usage, status, outcome, started)

    async def _finish(
        self,
        endpoint: str,
        model: str,
        access: ModelAccess,
        hold: Hold,
        usage: Usage,
        status: int,
        outcome: str,
        started: float,
    ) -> None:
        """Price a forwarded call from what the provider reported and settle it."""
        usage.finish()
        tokens, cost = Tokens(), 0.0
        if status < 400 and endpoint == "messages":
            tokens = usage.tokens()
            if outcome == "ok" and not usage.complete:
                outcome = "usage_incomplete"
            # A stream that ended early, whoever ended it, or that never reported its
            # totals may have been billed more than it showed: it settles at its hold or
            # at the usage seen, whichever is more, never at `message_start`'s numbers.
            cost = (
                cost_of(tokens, access.price)
                if outcome == "ok"
                else max(hold.amount, cost_of(tokens, access.price))
            )
        await self._settle(
            endpoint,
            model,
            secret=access.secret,
            tokens=tokens,
            cost=cost,
            status=status,
            outcome=outcome,
            started=started,
            hold=hold,
        )
