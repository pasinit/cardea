"""Bring-your-own MCP servers as one installed operation, `mcp.call` (ADR-047, slice a).

The host file (`config.py`) registers servers by alias; an agent names an alias and a tool.
Every call is checked, in order: the kernel's grant for `mcp.call` (live, per call); the
role's entry for the server and the tool allow-list (`server_not_allowed`,
`tool_not_allowed`); then it runs in its own bounded session (stdio: clean environment,
scratch directory, resource limits, killed afterwards; http: only the declared URL, same-origin
redirects only). Output is shortened to the server's `max_output_bytes`, is untrusted data,
and the receipt records it like any operation output. Errors carry a class name only.
"""

import json
from importlib.resources import files

from pydantic import JsonValue

from cardea.service.database import Fault
from cardea.service.operations import (
    Handler,
    OperationContext,
    OperationDescriptor,
    OperationRejected,
)
from cardea_mcp_ops.client import CallFailed, call_tool
from cardea_mcp_ops.config import McpConfig, load

__all__ = ["Mcp", "descriptors", "handlers"]

TRUNCATED = "\n[output truncated]"


def descriptors() -> tuple[OperationDescriptor, ...]:
    folder = files(__package__) / "descriptors"
    return tuple(
        OperationDescriptor.model_validate_json(entry.read_text())
        for entry in sorted(folder.iterdir(), key=lambda e: e.name)
        if entry.name.endswith(".json")
    )


class Mcp:
    def __init__(self, config: McpConfig) -> None:
        self.config = config

    async def call(
        self, arguments: dict[str, JsonValue], ctx: OperationContext
    ) -> dict[str, JsonValue]:
        alias, tool = str(arguments["server"]), str(arguments["tool"])
        role = f"{ctx.group}.{ctx.pool}" if ctx.group and ctx.pool else None
        server = self.config.servers.get(alias)
        if server is None or role is None or role not in server.roles:
            raise OperationRejected("This role may not use that server", "server_not_allowed")
        if tool not in server.tools:
            raise OperationRejected("That tool is not allowed on this server", "tool_not_allowed")
        raw = arguments.get("arguments") or {}
        assert isinstance(raw, dict)
        secret: str | None = None
        if server.credential is not None:
            # The kernel resolves the host's binding for this caller; the value goes only into
            # the call to the server, never into arguments, output, errors or the receipt.
            reader = ctx.read_tool_credential
            secret = reader(server.credential) if reader is not None else None
            if secret is None:
                raise OperationRejected(
                    "No credential is bound for this server", "credential_unavailable"
                )
        try:
            result = await call_tool(server, tool, raw, secret)
        except CallFailed as error:
            # The server may have acted before failing: leave the effect uncertain.
            raise RuntimeError(f"The MCP call failed ({error})") from None
        limit = server.max_output_bytes
        text, truncated = str(result["text"]), False
        if len(text.encode()) > limit:
            text = text.encode()[: limit - len(TRUNCATED)].decode(errors="ignore") + TRUNCATED
            truncated = True
        output: dict[str, JsonValue] = {
            "server": alias,
            "tool": tool,
            "is_error": bool(result["is_error"]),
            "text": text,
            "truncated": truncated,
        }
        structured = result["structured"]
        if structured is not None and len(json.dumps(structured).encode()) <= limit:
            output["structured"] = structured
        return output


def handlers(mcp: Mcp) -> dict[str, Handler]:
    return {"mcp.call": mcp.call}


_DEFAULT: Mcp | None = None


async def call(arguments: dict[str, JsonValue], ctx: OperationContext) -> dict[str, JsonValue]:
    global _DEFAULT
    if _DEFAULT is None:
        try:
            _DEFAULT = Mcp(load())
        except (Fault, OSError):
            raise OperationRejected(
                "The MCP configuration is unreadable", "mcp_config_invalid"
            ) from None
    return await _DEFAULT.call(arguments, ctx)
