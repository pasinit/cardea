"""The Claude Agent SDK harness: one bounded session whose only tools are Cardea's.

ADR-027 introduced it as the first session adapter; ADR-033 makes it one harness of many.

The kernel treats a session as an opaque unit. Every tool it can use is served by the
per-attempt Cardea MCP endpoint; the adapter's job is to make sure nothing else is.
"""

import logging
import os
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cardea.runtime import activity as activities
from cardea.runtime import workspace
from cardea.runtime.activity import AttemptActivity
from cardea.runtime.commands import CommandRecorder
from cardea.runtime.harness import (
    PROXY_VARIABLES,
    Harness,
    HarnessRequest,
    HarnessResult,
    tool_timeout_ms,
)

# Inherited variables a session may keep; all others are blanked (secrets included). Inside
# a confined worker the proxy variables are the only route to the model API.
INHERITED = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "TZ",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        # The profile's persistent tool cache and package-manager settings (ADR-042).
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "UV_PYTHON_DOWNLOADS",
        "UV_LINK_MODE",
        "MYPY_CACHE_DIR",
        *PROXY_VARIABLES,
    }
)
# A workspace's built-in tools; file tools only under the working directory (as in the
# `code.session` harness, ADR-037).
WORKSPACE_TOOLS = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
WORKSPACE_ALLOWED = ("Bash", "Read(./**)", "Edit(./**)", "Write(./**)", "Glob", "Grep")
# Name of the MCP server entry; Claude Code exposes its tools as mcp__cardea__<tool>.
SERVER_NAME = "cardea"
# Largest single message the SDK reads from the CLI. The CLI echoes each tool result,
# images included (base64), as one stream message; the SDK's 1 MiB default would end the
# session on a result carrying screenshots (the tool endpoint sends at most 6 MiB of image
# bytes per result, about 8 MiB as base64), or on a PNG the session reads with its file tool.
MAX_MESSAGE_BYTES = 32 * 1048576


def direct_endpoint(mcp_url: str) -> dict[str, str]:
    """NO_PROXY values that keep the tool endpoint off the proxy, when a proxy is set.

    The worker's profile already lists the endpoint address in NO_PROXY; this only adds the
    endpoint's host if a proxy is configured without it, and adds nothing otherwise.
    """
    if not any(os.environ.get(name) for name in PROXY_VARIABLES[:4]):
        return {}
    host = urlsplit(mcp_url).hostname or ""
    values = {}
    for name in ("NO_PROXY", "no_proxy"):
        listed = [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]
        if host and host not in listed:
            values[name] = ",".join([*listed, host])
    return values


# The first harness predates the harness contract; its names remain as aliases.
SessionRequest = HarnessRequest
AgentSession = Harness


class SessionResult(HarnessResult):
    """A `HarnessResult` built from the first adapter's fields (`is_error`, `stop_reason`)."""

    def __init__(
        self,
        *,
        text: str,
        is_error: bool,
        cost_usd: float | None = None,
        turns: int = 0,
        stop_reason: str = "",
        usage: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            text=text,
            success=not is_error,
            failure_reason=(stop_reason or "error") if is_error else None,
            cost_usd=cost_usd,
            turns=turns,
            stop_reason=stop_reason,
            usage=usage or {},
        )


class ClaudeAgentSession:
    """Claude Agent SDK session with every built-in tool and setting source disabled.

    It holds exactly one credential, or none when it is `keyless`: a request that carries
    `model_url` is served by the kernel's model proxy (ADR-043), and the session then gets that
    URL and the attempt token in place of any key. A keyless session only runs in proxy mode.
    """

    def __init__(
        self,
        *,
        model: str | None,
        api_key: str | None = None,
        oauth_token: str | None = None,
        keyless: bool = False,
    ) -> None:
        if keyless:
            if api_key is not None or oauth_token is not None:
                raise ValueError("A keyless session holds no credential")
        elif (api_key is None) == (oauth_token is None):
            raise ValueError("Select exactly one credential")
        self.model = model
        self.api_key = api_key
        self.oauth_token = oauth_token
        self.keyless = keyless

    @property
    def subscription(self) -> bool:
        """Whether the session holds a Claude subscription token of its own. Through the
        kernel's model proxy it then runs in pass-through mode (ADR-043)."""
        return self.oauth_token is not None

    def options(self, request: HarnessRequest, workdir: Path) -> dict[str, Any]:
        server: dict[str, Any] = {
            "type": "http",
            "url": request.mcp_url,
            "headers": {"Authorization": f"Bearer {request.mcp_token}"},
        }
        # Claude Code bounds each MCP tool call three ways: a per-call timeout, the HTTP
        # request timeout (60 s unless raised) and an idle timeout (5 min for HTTP servers).
        # The per-server `timeout` (ms) raises all three for this server; MCP_TOOL_TIMEOUT
        # is the documented global equivalent and gets the same value.
        timeout = tool_timeout_ms(request)
        if timeout is not None:
            server["timeout"] = timeout
        mcp_tools = [f"mcp__{SERVER_NAME}__{name}" for name in request.tool_names]
        if self.keyless and request.model_url is None:
            raise ValueError("No credential and no model proxy: the session cannot reach the model")
        space = request.workspace
        return {
            "system_prompt": request.system_prompt
            + (workspace.instructions(space.repositories, workdir) if space else ""),
            # No built-in tools at all: shell, files, web, scheduling and subagents are off,
            # unless the run has a workspace (ADR-037 amendment 2026-11-24): then editing
            # and a shell, with the file tools scoped to the working directory.
            "tools": list(WORKSPACE_TOOLS) if space else [],
            "allowed_tools": [*WORKSPACE_ALLOWED, *mcp_tools] if space else mcp_tools,
            "mcp_servers": {SERVER_NAME: server},
            # Ignore any MCP servers, settings, skills or plugins found on the host.
            "strict_mcp_config": True,
            "setting_sources": [],
            "permission_mode": "bypassPermissions",
            "max_turns": request.max_turns,
            "max_budget_usd": request.max_cost_usd,
            "model": request.model or self.model,
            **({"effort": request.effort} if request.effort is not None else {}),
            "cwd": str(workdir),
            "max_buffer_size": MAX_MESSAGE_BYTES,
            # The SDK starts the CLI with the service's whole environment and layers this
            # mapping on top, so every inherited variable outside a small allow-list is
            # blanked: the CLI gets its credential, a private home and nothing else.
            "env": {
                **{name: "" for name in os.environ if name not in INHERITED},
                "HOME": str(workdir),
                **self.model_environment(request),
                "ENABLE_TOOL_SEARCH": "false",
                "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                **({"MCP_TOOL_TIMEOUT": str(timeout)} if timeout is not None else {}),
                # Explicit rather than left to the SDK's merge of the parent environment.
                **{name: os.environ[name] for name in PROXY_VARIABLES if name in os.environ},
                **direct_endpoint(request.mcp_url),
                **({"TRACEPARENT": request.traceparent} if request.traceparent else {}),
                **(
                    workspace.environment(
                        workdir,
                        space.upload_url,
                        request.mcp_token,
                        space.memory_url,
                        space.repositories,
                    )
                    if space
                    else {}
                ),
            },
        }

    def model_environment(self, request: HarnessRequest) -> dict[str, str]:
        """How the CLI reaches the model: the kernel's proxy, with the attempt's token as its
        bearer and no key at all; the proxy with the session's own subscription token, the
        attempt proved by a custom header (pass-through); or the session's own credential
        straight to the provider (compatibility, no proxy)."""
        if request.model_url is not None and request.model_passthrough:
            if self.oauth_token is None:
                raise ValueError("Pass-through needs the session's own subscription token")
            return {
                "ANTHROPIC_BASE_URL": request.model_url,
                "CLAUDE_CODE_OAUTH_TOKEN": self.oauth_token,
                "ANTHROPIC_API_KEY": "",
                # Claude Code sends this beside its own `Authorization`; the proxy needs it
                # to know which attempt the call is for, and drops it before forwarding.
                "ANTHROPIC_CUSTOM_HEADERS": f"x-cardea-attempt: {request.mcp_token}",
            }
        if request.model_url is not None:
            return {
                "ANTHROPIC_BASE_URL": request.model_url,
                "ANTHROPIC_AUTH_TOKEN": request.mcp_token,
                "ANTHROPIC_API_KEY": "",
                "CLAUDE_CODE_OAUTH_TOKEN": "",
            }
        return {
            "ANTHROPIC_API_KEY": self.api_key or "",
            "CLAUDE_CODE_OAUTH_TOKEN": self.oauth_token or "",
        }

    async def run(self, request: HarnessRequest) -> HarnessResult:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        activity = activities.current()
        space = request.workspace
        activity.redact(
            request.mcp_token,
            self.api_key,
            self.oauth_token,
            space.commands_token if space is not None else None,
        )
        began = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="cardea-session-") as directory:
            os.chmod(directory, 0o700)
            if request.workspace is not None:
                try:
                    workspace.prepare(
                        Path(directory), request.workspace.repositories, request.memory
                    )
                except workspace.WorkspaceRefused as refused:
                    activity.event(f"workspace refused: {refused}", logging.WARNING)
                    return HarnessResult.failed("workspace_unavailable")
                activity.event("workspace ready", repositories=len(request.workspace.repositories))
            # Every tool call of a workspace session is recorded (ADR-042): by hooks that
            # run in this process, which the agent's shell cannot reach.
            recorder = (
                CommandRecorder(space.commands_url, space.commands_token, activity=activity)
                if space is not None and space.commands_url and space.commands_token
                else None
            )
            options = ClaudeAgentOptions(
                **self.options(request, Path(directory)),
                # The CLI's stderr, line by line, bounded and scrubbed (never a debug dump).
                stderr=activity.harness_output,
                hooks=recorder.hooks() if recorder is not None else None,
            )
            result: ResultMessage | None = None
            activity.event("sdk session starting")
            try:
                async with recorder if recorder is not None else nullcontext():
                    async for message in query(prompt=request.prompt, options=options):
                        observe(activity, message)
                        if isinstance(message, ResultMessage):
                            result = message
            except Exception as error:
                activity.event(
                    "sdk session failed",
                    logging.WARNING,
                    error=type(error).__name__,
                    returncode=getattr(error, "exit_code", None),
                    duration_s=round(time.monotonic() - began, 3),
                )
                raise
        activity.event("sdk session ended", duration_s=round(time.monotonic() - began, 3))
        if result is None:
            return HarnessResult.failed("no_result")
        stop = str(result.stop_reason or result.subtype)
        return HarnessResult(
            text=result.result or "",
            success=not result.is_error,
            failure_reason=(stop or "error") if result.is_error else None,
            cost_usd=result.total_cost_usd,
            turns=result.num_turns,
            stop_reason=stop,
            usage=dict(result.usage or {}),
        )


def observe(activity: AttemptActivity, message: object) -> None:
    """Log one SDK message as metadata: kinds, counts, tool names, codes; never content."""
    from claude_agent_sdk import (
        AssistantMessage,
        RateLimitEvent,
        ResultMessage,
        SystemMessage,
        ToolUseBlock,
        UserMessage,
    )

    if isinstance(message, AssistantMessage):
        usage = message.usage or {}
        activity.model_activity(
            "turn",
            logging.WARNING if message.error else logging.INFO,
            blocks=",".join(type(block).__name__ for block in message.content),
            tools=[b.name for b in message.content if isinstance(b, ToolUseBlock)] or None,
            stop_reason=message.stop_reason,
            error=message.error,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
        )
    elif isinstance(message, UserMessage):
        # Tool results went back to the model; the next model call is now in flight.
        activity.model_activity("request", logging.DEBUG)
    elif isinstance(message, ResultMessage):
        activity.model_activity(
            "result",
            logging.WARNING if message.is_error else logging.INFO,
            outcome=message.subtype,
            stop_reason=message.stop_reason,
            turns=message.num_turns,
            cost_usd=message.total_cost_usd,
            code=message.api_error_status,
            reason=message.terminal_reason,
        )
    elif isinstance(message, SystemMessage):
        servers = message.data.get("mcp_servers") if isinstance(message.data, dict) else None
        mcp = (
            [f"{s.get('name')}:{s.get('status')}" for s in servers if isinstance(s, dict)]
            if isinstance(servers, list)
            else None
        )
        activity.event(f"sdk system message: {message.subtype}", step=message.subtype, mcp=mcp)
    elif isinstance(message, RateLimitEvent):
        info = message.rate_limit_info
        activity.model_activity(
            "rate_limit",
            logging.INFO if info.status == "allowed" else logging.WARNING,
            outcome=info.status,
            reason=info.rate_limit_type,
        )
    else:
        activity.event(f"sdk message: {type(message).__name__}", logging.DEBUG)
