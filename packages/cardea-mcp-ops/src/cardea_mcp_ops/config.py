"""Host-owner configuration of registered MCP servers (ADR-047, slice a).

One private JSON file, named by `CARDEA_MCP_CONFIG` (default `/etc/cardea/mcp.json`):

```json
{"servers": {
  "ledger": {"transport": "stdio", "command": ["/opt/ledger/server"], "tools": ["add_entry"],
             "roles": ["eng.dev"]},
  "tickets": {"transport": "http", "url": "https://tickets.example/mcp", "tools": ["search"],
              "roles": ["eng.product"], "credential": "tickets-token"}}}
```

- The model names a server alias and a tool; the command, URL and credential live only here.
- `tools` is an allow-list of tool names; `roles` lists the roles (`<group>.<pool>`) that may
  call the server. The kernel's own grant for `mcp.call` is checked first, on every call.
- `credential` is only a named reference. The kernel resolves it per call from the host's
  credential bindings, purpose `tool:<name>`, and injects it: an `Authorization: Bearer` header
  for http, the `CARDEA_CREDENTIAL` variable for stdio. The model never sees it.
  Never put a secret in this file: there is no field for one (no `env`, no headers).
"""

import os
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cardea.service.database import Fault, private_file

Alias = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,63}$")]
ToolName = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")]
Role = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Server(Record):
    transport: Literal["stdio", "http"]
    # stdio: an absolute program path and its arguments, run with a clean environment.
    command: Annotated[tuple[str, ...], Field(min_length=1, max_length=32)] | None = None
    # http: the one endpoint the call may reach; a redirect off its origin is never followed.
    url: Annotated[str, Field(strict=True, max_length=512)] | None = None
    tools: Annotated[tuple[ToolName, ...], Field(min_length=1, max_length=64)]
    roles: Annotated[tuple[Role, ...], Field(min_length=1, max_length=64)]
    credential: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")] | None = None
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=55)] = 20
    max_output_bytes: Annotated[int, Field(strict=True, ge=256, le=49152)] = 16384
    # stdio only: the address-space limit of the server process.
    memory_mb: Annotated[int, Field(strict=True, ge=64, le=8192)] = 2048

    @model_validator(mode="after")
    def shape(self) -> Self:
        if self.transport == "stdio":
            if self.url is not None or self.command is None:
                raise ValueError("a stdio server has a command and no url")
            if not os.path.isabs(self.command[0]):
                raise ValueError("the command's program is an absolute path")
        else:
            if self.command is not None or self.url is None:
                raise ValueError("an http server has a url and no command")
            parts = urlsplit(self.url)
            if parts.scheme == "https":
                pass
            elif not (parts.scheme == "http" and parts.hostname in LOOPBACK):
                raise ValueError("an http server uses https, or http on loopback")
            if parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError("the url holds no credentials, query or fragment")
            if not parts.hostname:
                raise ValueError("the url names a host")
        return self


class McpConfig(Record):
    servers: Annotated[dict[Alias, Server], Field(min_length=1, max_length=64)]


def load(path: Path | None = None) -> McpConfig:
    """Read the private host-owner file."""
    location = path or Path(os.environ.get("CARDEA_MCP_CONFIG", "/etc/cardea/mcp.json"))
    data = private_file(location)
    try:
        return McpConfig.model_validate_json(data)
    except ValueError:
        # Never echo the file or the validation error: they hold commands and hosts.
        raise Fault("mcp_config_invalid", "The MCP configuration is invalid", 500) from None
