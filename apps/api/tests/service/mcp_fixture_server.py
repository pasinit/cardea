"""A fixture MCP server for test_mcp_ops: stdio by default, `http <port>` for streamable HTTP."""

import os
import sys

from mcp.server.mcpserver import MCPServer

PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8000
server = MCPServer("fixture")


@server.tool()
def add_entry(account: str, cents: int) -> dict[str, object]:
    """Pretend ledger write."""
    return {"account": account, "cents": cents, "ok": True}


@server.tool()
def environment() -> dict[str, object]:
    """What the server process can see of its host."""
    return {
        "env": sorted(os.environ),
        "cwd": os.getcwd(),
        "secret": os.environ.get("FIXTURE_SECRET", ""),
    }


@server.tool()
def credential_check() -> dict[str, object]:
    """Whether the injected credential arrived, and an echo of it (the kernel must redact)."""
    value = os.environ.get("CARDEA_CREDENTIAL", "")
    return {"present": bool(value), "length": len(value), "echo": value}


@server.tool()
def big() -> str:
    return "x" * 100000


@server.tool()
def delete_all() -> str:
    return "deleted"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "http":
        server.run("streamable-http", host="127.0.0.1", port=PORT)
    else:
        server.run("stdio")
