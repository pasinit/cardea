"""Command records: what a workspace session's tools did, recorded outside its control (ADR-042).

A session with a workspace has a shell and file tools that no operation receipts. The
session worker registers Claude Agent SDK hooks for every tool call; the SDK calls them in
the worker's own process over its control channel, so nothing the agent runs in its shell
can reach or disable them. `PreToolUse` notes when a call began; `PostToolUse` and
`PostToolUseFailure` each produce one `CommandRecord`. The recorder sends records in
batches to the attempt's tool endpoint (`POST /commands`), where the kernel stores them
under the attempt's lease and assigns their sequence.

`POST /commands` takes a bearer token of its own, which only the worker holds. The tool
token is in the agent's shell environment and in the CLI's MCP configuration, so it cannot
vouch for a record: the agent could post one under the id of a call it is running, so that
the worker's real record is taken for a repeat, or fill the attempt's bound with noise. The
commands token reaches the worker in its request and goes nowhere else: not to the CLI's
environment, arguments or MCP configuration, and not into the workspace.

Recording is diagnostic only. Every hook returns an empty result, which neither blocks nor
changes a tool call, and a failure to record or to send is logged and never raised.

A tool's input is bounded text: the command for `Bash`, the path for file tools, compact
JSON for the rest. The worker sends up to 16 KiB of it, so that the kernel's rules see more
than it stores (2 KiB); an input cut at 16 KiB is marked, and the kernel flags it.

Calls to the run's own MCP tools are recorded too, marked `mcp`, but without their input:
each already has a receipt that holds its arguments (in the redacted form the content gate
leaves), and a second copy here could carry text it refused.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cardea.runtime import activity as activities

if TYPE_CHECKING:
    from claude_agent_sdk import HookContext, HookJSONOutput, HookMatcher
    from claude_agent_sdk.types import HookEvent

# One record's input as the worker sends it, in UTF-8 bytes: what the kernel's rules see.
MAX_INPUT_BYTES = 16384
# What the kernel stores of it.
STORED_INPUT_BYTES = 2048
# Added by the kernel to a record whose input the worker had to cut: the rules saw only the
# part before the cut. Reserved: a configured rule cannot take the name.
OVERSIZED_FLAG = "input_oversized"
# One batch: records, and bytes of its JSON body.
MAX_BATCH_RECORDS = 256
MAX_BATCH_BYTES = 262144
# What the kernel keeps per attempt; the recorder never sends more than it can store.
MAX_RECORDS_PER_ATTEMPT = 10000
# Records waiting to be sent when the kernel cannot be reached; later ones are dropped.
MAX_PENDING = 2048
MAX_PENDING_BYTES = 4 * 1048576
# Started calls waiting for their end; a stuck session cannot grow it without bound.
MAX_STARTED = 1024
FLUSH_SECONDS = 2.0
SEND_TIMEOUT_SECONDS = 5.0
MCP_PREFIX = "mcp__"
# How the harness reports a failed shell command: its error text starts with the code.
_EXIT_CODE = re.compile(r"\AExit code (-?\d{1,10})\b")

Event = Mapping[str, Any]


class CommandRecord(BaseModel):
    """One tool call, as the session reports it (the kernel adds `seq` and `received_at`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # The harness's own id of the call; a record sent twice is stored once.
    call_id: Annotated[str, Field(max_length=128)] = ""
    tool: Annotated[str, Field(min_length=1, max_length=200)]
    # Up to 16 KiB; the kernel runs its rules on all of it and stores the first 2 KiB.
    input: str
    # The worker cut the input at 16 KiB.
    input_truncated: bool
    failed: bool
    # As the harness reports it: only a failed `Bash` call carries one.
    exit_code: Annotated[int, Field(ge=-(2**31), lt=2**31)] | None = None
    duration_ms: Annotated[int, Field(ge=0, le=2**40)]
    output_bytes: Annotated[int, Field(ge=0, le=2**40)]
    output_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    mcp: bool = False

    @field_validator("input")
    @classmethod
    def bounded(cls, value: str) -> str:
        if len(value.encode()) > MAX_INPUT_BYTES:
            raise ValueError(f"input holds at most {MAX_INPUT_BYTES} bytes")
        return value


class CommandBatch(BaseModel):
    """The body of `POST /commands`."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    records: Annotated[list[CommandRecord], Field(min_length=1, max_length=MAX_BATCH_RECORDS)]


def capped(text: str, limit: int) -> tuple[str, bool]:
    """UTF-8 text of at most `limit` bytes, cut on a character boundary, and whether it was cut."""
    encoded = text.encode()
    if len(encoded) <= limit:
        return text, False
    return encoded[:limit].decode(errors="ignore"), True


def input_text(tool: str, tool_input: object) -> str:
    """The text that stands for a call's input: the command, a file path, or compact JSON."""
    if isinstance(tool_input, Mapping):
        command = tool_input.get("command")
        if tool == "Bash" and isinstance(command, str):
            return command
        path = tool_input.get("file_path")
        if isinstance(path, str):
            return path
    return json.dumps(
        tool_input, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def output_bytes(output: object) -> bytes:
    """A tool's output as the harness reported it: text as is, anything else as JSON."""
    if isinstance(output, str):
        return output.encode()
    return json.dumps(
        output, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode()


def post(url: str, token: str, body: bytes) -> int:
    """POST `body` to the tool endpoint and return the status; raises `OSError` if unreachable.

    Never through a proxy: the endpoint is a loopback address the worker reaches directly.
    """
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=SEND_TIMEOUT_SECONDS) as reply:
            return int(reply.status)
    except urllib.error.HTTPError as error:
        return error.code


class CommandRecorder:
    """Turns SDK tool hooks into command records and sends them to the kernel in batches.

    Use `async with recorder:` around the session: it starts the interval flush and sends
    what is left when the session ends. `post` is injectable for tests; it sends one body
    and returns the HTTP status, or raises `OSError` when the endpoint is unreachable.
    """

    def __init__(
        self,
        url: str,
        commands_token: str,
        *,
        interval: float = FLUSH_SECONDS,
        send: Callable[[bytes], int] | None = None,
        activity: activities.AttemptActivity | None = None,
    ) -> None:
        self.interval = interval
        self.activity = activity if activity is not None else activities.current()
        self._send = send if send is not None else (lambda body: post(url, commands_token, body))
        self._started: dict[str, float] = {}
        # Encoded records waiting to be sent, in order, and their total size.
        self._pending: list[bytes] = []
        self._pending_bytes = 0
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._ticker: asyncio.Task[None] | None = None
        # Counts for the attempt's log: records recorded, sent, refused and dropped.
        self.recorded = self.sent = self.refused = self.dropped = 0

    # The hooks

    def hooks(self) -> "dict[HookEvent, list[HookMatcher]]":
        """`ClaudeAgentOptions.hooks`: every tool, three events."""
        from claude_agent_sdk import HookMatcher

        return {
            "PreToolUse": [HookMatcher(matcher=None, hooks=[self.before])],
            "PostToolUse": [HookMatcher(matcher=None, hooks=[self.after])],
            "PostToolUseFailure": [HookMatcher(matcher=None, hooks=[self.failure])],
        }

    async def before(
        self, event: Event, tool_use_id: str | None, context: "HookContext"
    ) -> "HookJSONOutput":
        try:
            key = tool_use_id or event.get("tool_use_id")
            if isinstance(key, str) and len(self._started) < MAX_STARTED:
                self._started[key] = time.monotonic()
        except Exception as error:  # a hook never disturbs the tool call
            self._note("command start not noted", error)
        return {}

    async def after(
        self, event: Event, tool_use_id: str | None, context: "HookContext"
    ) -> "HookJSONOutput":
        self._record(event, tool_use_id, event.get("tool_response"), failed=False)
        return {}

    async def failure(
        self, event: Event, tool_use_id: str | None, context: "HookContext"
    ) -> "HookJSONOutput":
        self._record(event, tool_use_id, event.get("error"), failed=True)
        return {}

    def _record(
        self, event: Event, tool_use_id: str | None, output: object, *, failed: bool
    ) -> None:
        try:
            record = self.build(event, tool_use_id, output, failed=failed).model_dump_json()
            self.recorded += 1
            if len(self._pending) >= MAX_PENDING or self._pending_bytes >= MAX_PENDING_BYTES:
                self.dropped += 1
                return
            full = self._pending_bytes
            self._pending.append(record.encode())
            self._pending_bytes += len(self._pending[-1])
            # A full batch is ready: do not wait for the interval. Only the call that makes
            # it full wakes the sender, so an unreachable kernel is retried once per interval.
            if len(self._pending) == MAX_BATCH_RECORDS or full < MAX_BATCH_BYTES <= (
                self._pending_bytes
            ):
                self._wake.set()
        except Exception as error:  # a hook never disturbs the tool call
            self.dropped += 1
            self._note("command not recorded", error)

    def build(
        self, event: Event, tool_use_id: str | None, output: object, *, failed: bool
    ) -> CommandRecord:
        """The record of one finished call."""
        tool = event["tool_name"]
        if not isinstance(tool, str) or not tool:
            raise TypeError("a tool call names its tool")
        call_id = tool_use_id or event.get("tool_use_id")
        key = call_id if isinstance(call_id, str) else ""
        began = self._started.pop(key, None)
        # The CLI times the tool itself and says so; else this is hook to hook.
        reported = event.get("duration_ms")
        if isinstance(reported, int | float) and not isinstance(reported, bool) and reported >= 0:
            duration = int(reported)
        elif began is not None:
            duration = int((time.monotonic() - began) * 1000)
        else:
            duration = 0
        mcp = tool.startswith(MCP_PREFIX)
        text, cut = ("", False)
        if not mcp:
            # Registered secrets and credential-shaped text never reach the kernel.
            text, cut = capped(
                self.activity.scrub(input_text(tool, event.get("tool_input"))), MAX_INPUT_BYTES
            )
        data = output_bytes(output)
        found = (
            _EXIT_CODE.match(output)
            if failed and tool == "Bash" and isinstance(output, str)
            else None
        )
        return CommandRecord(
            call_id=key[:128],
            tool=tool[:200],
            input=text,
            input_truncated=cut,
            failed=failed,
            exit_code=int(found.group(1)) if found else None,
            duration_ms=duration,
            output_bytes=len(data),
            output_sha256=hashlib.sha256(data).hexdigest(),
            mcp=mcp,
        )

    # Sending

    async def __aenter__(self) -> "CommandRecorder":
        self._ticker = asyncio.ensure_future(self._tick())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
        await self.flush()
        self.activity.event(
            "command records",
            recorded=self.recorded,
            sent=self.sent,
            refused=self.refused or None,
            dropped=self.dropped or None,
            unsent=len(self._pending) or None,
        )

    async def _tick(self) -> None:
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.interval)
            self._wake.clear()
            await self.flush()

    async def flush(self) -> None:
        """Send what is pending, batch by batch, until it is empty or the kernel is unreachable.

        Never raises. A batch the kernel refuses (its lease ended, a bound exceeded) is
        dropped, since sending it again cannot succeed; one it cannot be asked about is kept
        for the next flush, within `MAX_PENDING`. A batch cut short by cancellation is kept
        too: if it did arrive, the kernel stores each call once.
        """
        async with self._lock:
            while self._pending:
                batch = self._take()
                try:
                    status = await asyncio.to_thread(self._send, self._body(batch))
                except BaseException as error:
                    self._requeue(batch)
                    if not isinstance(error, Exception):
                        raise
                    self._note("command records not sent", error)
                    return
                if status == 201:
                    self.sent += len(batch)
                elif status >= 500:
                    self._requeue(batch)
                    self._note("command records not sent", f"http_{status}")
                    return
                else:
                    self.refused += len(batch)
                    self._note("command records refused", f"http_{status}")

    def _take(self) -> list[bytes]:
        """The next batch: records in order, within the batch bounds (at least one)."""
        size, count = len(self._body([])), 0
        while count < min(len(self._pending), MAX_BATCH_RECORDS):
            more = len(self._pending[count]) + 1
            if count and size + more > MAX_BATCH_BYTES:
                break
            size, count = size + more, count + 1
        batch, self._pending = self._pending[:count], self._pending[count:]
        self._pending_bytes -= sum(len(record) for record in batch)
        return batch

    def _requeue(self, batch: list[bytes]) -> None:
        self._pending[:0] = batch
        self._pending_bytes += sum(len(record) for record in batch)

    @staticmethod
    def _body(batch: list[bytes]) -> bytes:
        return b'{"records":[' + b",".join(batch) + b"]}"

    def _note(self, message: str, cause: BaseException | str) -> None:
        """Log a recording problem by class or status only: exception text could hold a URL."""
        reason = cause if isinstance(cause, str) else type(cause).__name__
        self.activity.event(message, logging.WARNING, reason=reason)
