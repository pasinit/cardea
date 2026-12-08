"""A scripted Anthropic Messages API server for model-proxy tests (ADR-043).

No real provider is ever called: the proxy under test is pointed at this server's base URL.
Each `POST /v1/messages` takes the next scripted reply and is recorded with its headers, so a
test can assert which key and beta flags the proxy sent. Replies stream as server-sent events
when the request asks for it (the Claude Code CLI always does) and as one JSON message
otherwise. Every key here is an obviously fake test value.
"""

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any


@dataclass
class Reply:
    text: str = "done"
    # (tool name, input) the model "calls"; empty for a plain text reply.
    tool_uses: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    input_tokens: int = 100
    output_tokens: int = 20
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # A non-200 answer: the status and its Anthropic-shaped error body's type.
    status: int = 200
    error_type: str = "api_error"
    # Seconds to wait before answering, to exercise timeouts and in-flight calls.
    delay: float = 0.0
    # Streaming only: seconds between content events, so a client can disconnect midway.
    pause: float = 0.0
    # Streaming only: stop after this many events, without the final `message_delta`. With
    # `cut`, the connection then breaks as a provider's would (the body is short of its
    # declared length); otherwise the stream just ends.
    stop_after: int | None = None
    cut: bool = False


@dataclass
class Received:
    path: str
    headers: dict[str, str]
    body: bytes
    query: str = ""

    @property
    def json(self) -> dict[str, Any]:
        document: dict[str, Any] = json.loads(self.body or b"{}")
        return document


class FakeAnthropic:
    def __init__(
        self,
        replies: list[Reply] | None = None,
        *,
        repeat: bool = False,
        keys: set[str] | None = None,
    ) -> None:
        self.replies = list(replies or [])
        # Keep answering with the last reply instead of running out.
        self.repeat = repeat
        # When set, only these values (as `x-api-key` or `Bearer`) are accepted: else 401.
        self.keys = keys
        # Extra headers on every answer (rate limits, `x-should-retry`, cookies...).
        self.response_headers: dict[str, str] = {}
        self.received: list[Received] = []
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def messages(self) -> list[Received]:
        return [r for r in self.received if r.path == "/v1/messages"]

    def _next(self) -> Reply:
        with self._lock:
            if self.replies:
                return (
                    self.replies.pop(0)
                    if len(self.replies) > 1 or not self.repeat
                    else self.replies[0]
                )
            return Reply(text="Nothing left to do.")

    def __enter__(self) -> "FakeAnthropic":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                path, _, query = self.path.partition("?")
                with fake._lock:
                    fake.received.append(Received(path, headers, b"", query))
                self._json(404, _error("not_found_error", "no such route"))

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length)
                headers = {k.lower(): v for k, v in self.headers.items()}
                path, _, query = self.path.partition("?")
                with fake._lock:
                    fake.received.append(Received(path, headers, body, query))
                supplied = headers.get("x-api-key") or headers.get(
                    "authorization", ""
                ).removeprefix("Bearer ")
                if fake.keys is not None and supplied not in fake.keys:
                    self._json(401, _error("authentication_error", "invalid x-api-key"))
                    return
                if path == "/v1/messages/count_tokens":
                    self._json(200, {"input_tokens": 42})
                    return
                if path != "/v1/messages":
                    self._json(404, _error("not_found_error", "no such route"))
                    return
                request = json.loads(body or b"{}")
                reply = fake._next()
                if reply.delay:
                    time.sleep(reply.delay)
                if reply.status != 200:
                    self._json(reply.status, _error(reply.error_type, "scripted failure"))
                elif request.get("stream"):
                    self._stream(request, reply)
                else:
                    self._json(200, _message(request, reply))

            def _json(self, status: int, document: dict[str, Any]) -> None:
                data = json.dumps(document).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.send_header("request-id", "req_fake")
                for name, value in fake.response_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, request: dict[str, Any], reply: Reply) -> None:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-cache")
                self.send_header("request-id", "req_fake")
                self.send_header("connection", "close")
                if reply.cut:
                    self.send_header("content-length", "1000000")
                for name, value in fake.response_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    events = _events(request, reply)
                    if reply.stop_after is not None:
                        events = events[: reply.stop_after]
                    for index, (event, data) in enumerate(events):
                        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                        self.wfile.flush()
                        if reply.pause and index >= 1:
                            time.sleep(reply.pause)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def _error(kind: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": message}}


def usage(reply: Reply, *, output: int | None = None) -> dict[str, int]:
    return {
        "input_tokens": reply.input_tokens,
        "cache_creation_input_tokens": reply.cache_write_tokens,
        "cache_read_input_tokens": reply.cache_read_tokens,
        "output_tokens": reply.output_tokens if output is None else output,
    }


def _content(reply: Reply) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if reply.text:
        blocks.append({"type": "text", "text": reply.text})
    for index, (name, arguments) in enumerate(reply.tool_uses):
        blocks.append(
            {"type": "tool_use", "id": f"toolu_{index}", "name": name, "input": arguments}
        )
    return blocks


def _message(request: dict[str, Any], reply: Reply) -> dict[str, Any]:
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": request.get("model", "fake"),
        "content": _content(reply),
        "stop_reason": "tool_use" if reply.tool_uses else "end_turn",
        "stop_sequence": None,
        "usage": usage(reply),
    }


def _events(request: dict[str, Any], reply: Reply) -> list[tuple[str, dict[str, Any]]]:
    """The server-sent events of one streamed message, in the Messages API's order: input and
    cache tokens arrive in `message_start`, the final output tokens in `message_delta`."""
    start = {**_message(request, reply), "content": [], "stop_reason": None}
    start["usage"] = usage(reply, output=1)
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start}),
        ("ping", {"type": "ping"}),
    ]
    for index, block in enumerate(_content(reply)):
        if block["type"] == "text":
            events.append(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
            )
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": block["text"]},
                    },
                )
            )
        else:
            events.append(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {**block, "input": {}},
                    },
                )
            )
            events.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(block["input"]),
                        },
                    },
                )
            )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "tool_use" if reply.tool_uses else "end_turn",
                    "stop_sequence": None,
                },
                "usage": {"output_tokens": reply.output_tokens},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events
