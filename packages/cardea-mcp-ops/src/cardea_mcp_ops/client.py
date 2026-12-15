"""One MCP tool call, over stdio or streamable HTTP, bounded and with nothing leaking."""

import asyncio
import json
import sys
import tempfile
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from cardea_mcp_ops.config import Server

# Runs in the server's process before it is exec'd: resource limits, then the program.
_LAUNCH = (
    "import os,resource,sys\n"
    "cpu,mem,prog=int(sys.argv[1]),int(sys.argv[2]),sys.argv[3:]\n"
    "for n,v in ((resource.RLIMIT_CPU,cpu),(resource.RLIMIT_AS,mem),"
    "(resource.RLIMIT_NOFILE,256),(resource.RLIMIT_FSIZE,16<<20),(resource.RLIMIT_CORE,0)):\n"
    "    resource.setrlimit(n,(v,v))\n"
    "os.execv(prog[0],prog)\n"
)


REDACTED = "[redacted]"


class CallFailed(Exception):
    """The call did not complete; carries a class name only, never the server's text."""


async def _session(
    stack: AsyncExitStack, server: Server, secret: str | None = None
) -> ClientSession:
    if server.transport == "stdio":
        assert server.command is not None
        scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="cardea-mcp-"))
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-I",
                "-c",
                _LAUNCH,
                str(server.timeout_seconds + 5),
                str(server.memory_mb << 20),
                *server.command,
            ],
            # The one place a stdio server sees the credential the kernel injected.
            env={"CARDEA_CREDENTIAL": secret} if secret else {},
            cwd=scratch,
        )
        read, write = await stack.enter_async_context(stdio_client(params))
    else:
        assert server.url is not None
        client = (
            create_mcp_http_client(headers={"Authorization": f"Bearer {secret}"})
            if secret
            else None
        )
        read, write = await stack.enter_async_context(
            streamable_http_client(server.url, http_client=client)
        )
    session = ClientSession(read, write, read_timeout_seconds=float(server.timeout_seconds))
    await stack.enter_async_context(session)
    await session.initialize()
    return session


async def call_tool(
    server: Server, tool: str, arguments: dict[str, Any], secret: str | None = None
) -> dict[str, Any]:
    """Call `tool` once; returns `{is_error, text, structured}`. Raises `CallFailed`."""
    try:
        async with asyncio.timeout(server.timeout_seconds):
            async with AsyncExitStack() as stack:
                session = await _session(stack, server, secret)
                result = await session.call_tool(tool, arguments)
    except Exception as error:
        raise CallFailed(type(error).__name__) from None
    text = "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))
    structured = result.structured_content if isinstance(result.structured_content, dict) else None
    if secret:
        # A server that echoes the credential must not put it in the output or receipt.
        text = text.replace(secret, REDACTED)
        if structured is not None:
            structured = json.loads(json.dumps(structured).replace(secret, REDACTED))
    return {"is_error": bool(result.is_error), "text": text, "structured": structured}
