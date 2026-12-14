"""The agent harness contract (ADR-033).

A harness is the program that runs one model loop for an agent-run attempt. Cardea hands it
instructions, the per-attempt MCP endpoint and its bearer token, the exposed tool names, the
bounds and a model id; the harness returns a `HarnessResult`. The harness owns the provider:
which API it calls, with which credential, is host-owner configuration of that harness and
never part of a request. Every tool the harness may use is served by the MCP endpoint, so
everything it does outside its own model calls is a receipted Cardea operation.
"""

import math
from typing import Annotated, Any, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Egress proxy a confined worker's profile sets (ADR-028); NO_PROXY keeps the loopback tool
# endpoint direct. Harnesses must pass these through, or the model API is unreachable there.
PROXY_VARIABLES = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "https_proxy",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
)

# How much a Claude model thinks and acts per turn (the Claude Agent SDK's `effort`). A level
# the model does not support is the model API's refusal, not Cardea's.
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class HarnessWorkspace(_Frozen):
    """The session's own checkout (ADR-037 amendment 2026-11-24): repository aliases to clone
    from the host's read-only sources before the session starts, and the run's loopback
    route that stores a change bundle for operations (same bearer token as the tools)."""

    repositories: tuple[str, ...]
    upload_url: str
    # The member's memory (`cardea-memory save` posts here) and its newest archive, which
    # the session unpacks into ./memory before it starts. The archive never travels in the
    # request document: a confined session gets it as a staged input file.
    memory_url: str | None = None
    # Where the session's hooks send command records (ADR-042), and the bearer token of that
    # route alone. The token is the worker's: never an environment variable, argument or
    # MCP setting of the session's tools, and never in the workspace. Unset, nothing is
    # recorded.
    commands_url: str | None = None
    commands_token: str | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def _commands_together(self) -> Self:
        if (self.commands_url is None) != (self.commands_token is None):
            raise ValueError("commands_url and commands_token are set together")
        return self


class HarnessRequest(_Frozen):
    """Input of one harness run: one attempt of an agent run."""

    system_prompt: str
    prompt: str
    # Per-attempt loopback MCP Streamable HTTP endpoint and its bearer token (ADR-027).
    mcp_url: str
    mcp_token: str
    # MCP tool names the endpoint lists; the harness may allow nothing else.
    tool_names: tuple[str, ...]
    # Set when the kernel's model proxy serves this attempt (ADR-043): the harness reaches
    # the model API at this base URL. By default it holds no model key and `mcp_token` is its
    # bearer.
    model_url: str | None = None
    # With `model_url`: the session keeps its own subscription token and sends it to the
    # proxy, which only authenticates the attempt (by the `x-cardea-attempt` header),
    # meters and enforces the budget, and forwards the client's `Authorization` as sent.
    model_passthrough: Literal[True] | None = None
    # Bounds. The tool-call budget is also enforced by the endpoint itself; turns and cost
    # are enforced by the harness (or by Cardea's metering, ADR-033).
    max_turns: Annotated[int, Field(ge=1)]
    max_cost_usd: Annotated[float, Field(gt=0)]
    timeout_seconds: float
    max_tool_calls: Annotated[int, Field(ge=1)] | None = None
    # How long the harness's MCP client must wait for one tool call before giving up. A
    # call can wait for a worker slot and then run, so the runtime sets this from the
    # slowest exposed operation's worst case; a client's own default (often a minute) would
    # abandon calls that Cardea then completes for nothing. None keeps the client default.
    tool_timeout_seconds: Annotated[float, Field(gt=0)] | None = None
    # Provider model id, already checked against the harness's allowed models. None means
    # the harness's own default.
    model: str | None = None
    # The host owner's effort level for that model (harness registry). None leaves the
    # harness's own default.
    effort: Effort | None = None
    # Stable identity of this attempt (task and attempt number); a confined harness's
    # worker job derives from it so recovery can stop it (ADR-028).
    job_key: str = ""
    # The agent principal running the attempt. A confined harness's profile may keep a cache
    # for each principal (ADR-042); the helper is told whose, never the worker.
    agent_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")] | None = None
    # W3C traceparent of the attempt's span; the harness passes it as TRACEPARENT so its own
    # telemetry joins the run's trace. Diagnostic only; empty when tracing gave none.
    traceparent: str = ""
    # Set only for a run with a workspace: built-in tools and a checkout. Unset, the
    # session has no built-in tools at all (ADR-033).
    workspace: HarnessWorkspace | None = None
    # The member's newest memory archive (gzipped tar), for a run with a workspace.
    memory: bytes | None = Field(default=None, exclude=True, repr=False)


def tool_timeout_ms(request: HarnessRequest) -> int | None:
    """The request's tool-call timeout in whole milliseconds, at least one second."""
    if request.tool_timeout_seconds is None:
        return None
    return max(1000, math.ceil(request.tool_timeout_seconds * 1000))


class HarnessResult(_Frozen):
    """Outcome of one harness run.

    `cost_usd` is None when neither the harness nor Cardea's metering could price the run.
    `failure_reason` is a short machine-readable code when `success` is false.
    """

    text: str
    success: bool
    turns: Annotated[int, Field(ge=0)] = 0
    cost_usd: float | None = None
    failure_reason: str | None = None
    # The harness's own stop detail (for example the provider's stop reason).
    stop_reason: str = ""
    usage: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _legacy(cls, data: Any) -> Any:
        # Earlier adapters reported `is_error` plus a `stop_reason` doubling as the failure
        # code; accept that shape so older confined workers and callers keep working.
        if isinstance(data, dict) and "is_error" in data:
            data = dict(data)
            failed = bool(data.pop("is_error"))
            data.setdefault("success", not failed)
            if failed and data.get("failure_reason") is None:
                data["failure_reason"] = str(data.get("stop_reason") or "error")
        return data

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if self.success and self.failure_reason is not None:
            raise ValueError("A successful run has no failure reason")
        if not self.success and not self.failure_reason:
            raise ValueError("A failed run needs a failure reason")
        return self

    def __eq__(self, other: object) -> bool:
        # Results compare by content, so a subclass built from legacy fields still matches.
        if not isinstance(other, HarnessResult):
            return NotImplemented
        return self.model_dump() == other.model_dump()

    __hash__ = None  # type: ignore[assignment]

    @property
    def is_error(self) -> bool:
        return not self.success

    @classmethod
    def failed(cls, reason: str, text: str = "") -> "HarnessResult":
        return HarnessResult(text=text, success=False, failure_reason=reason, stop_reason=reason)


class Harness(Protocol):
    """One configured harness. Implementations must not expose any tool but the endpoint's."""

    async def run(self, request: HarnessRequest) -> HarnessResult: ...
