"""Host-owner configuration of registered HTTP APIs (ADR-048, slice b).

One private JSON file, named by `CARDEA_HTTP_CONFIG` (default `/etc/cardea/http.json`):

```json
{"apis": {
  "billing": {"base_url": "https://billing.example/v1", "roles": ["fin.ops"],
              "credential": "billing-token",
              "operations": {
                "get_invoice": {"method": "GET", "path": "/invoices/{id}"},
                "create_invoice": {"method": "POST", "path": "/invoices", "body": true}}}}}
```

- The model names an API alias and an operation; the base URL, method, path and credential
  live only here. Only these operations exist: there is no way to reach another path or host.
- `credential` is only a named reference; the kernel resolves it in a later slice (4c).
  There is no field for a secret: no headers, no credentials in the URL.
"""

import os
import re
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cardea.service.database import Fault, private_file

Alias = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,63}$")]
OpName = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Role = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
Param = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
LOOPBACK = ("127.0.0.1", "localhost", "::1")
PLACEHOLDER = re.compile(r"\{([A-Za-z][A-Za-z0-9_]{0,63})\}")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Operation(Record):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    # Relative to the API's base URL; `{name}` placeholders are filled from the call's `path`.
    path: Annotated[str, Field(strict=True, max_length=256, pattern=r"^/[A-Za-z0-9._~/{}:@-]*$")]
    # Query parameter names the call may set.
    query: Annotated[tuple[Param, ...], Field(max_length=32)] = ()
    # Whether the call carries a JSON body.
    body: bool = False

    @model_validator(mode="after")
    def shape(self) -> Self:
        if ".." in self.path.split("/"):
            raise ValueError("a path has no '..' segment")
        if self.body and self.method in ("GET", "DELETE"):
            raise ValueError("a GET or DELETE operation has no body")
        return self

    @property
    def placeholders(self) -> tuple[str, ...]:
        return tuple(PLACEHOLDER.findall(self.path))


class Api(Record):
    base_url: Annotated[str, Field(strict=True, max_length=512)]
    operations: Annotated[dict[OpName, Operation], Field(min_length=1, max_length=64)]
    roles: Annotated[tuple[Role, ...], Field(min_length=1, max_length=64)]
    credential: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")] | None = None
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=55)] = 20
    max_output_bytes: Annotated[int, Field(strict=True, ge=256, le=49152)] = 16384

    @model_validator(mode="after")
    def shape(self) -> Self:
        parts = urlsplit(self.base_url)
        if parts.scheme == "https":
            pass
        elif not (parts.scheme == "http" and parts.hostname in LOOPBACK):
            raise ValueError("an API uses https, or http on loopback")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("the base url holds no credentials, query or fragment")
        if not parts.hostname:
            raise ValueError("the base url names a host")
        return self


class HttpConfig(Record):
    apis: Annotated[dict[Alias, Api], Field(min_length=1, max_length=64)]


def load(path: Path | None = None) -> HttpConfig:
    """Read the private host-owner file."""
    location = path or Path(os.environ.get("CARDEA_HTTP_CONFIG", "/etc/cardea/http.json"))
    data = private_file(location)
    try:
        return HttpConfig.model_validate_json(data)
    except ValueError:
        # Never echo the file or the validation error: they hold hosts and paths.
        raise Fault("http_config_invalid", "The HTTP configuration is invalid", 500) from None
