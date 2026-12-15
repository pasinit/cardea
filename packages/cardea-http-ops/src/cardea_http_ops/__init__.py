"""HTTP APIs declared in the host file as one installed operation, `http.call` (ADR-048, slice b).

The host file (`config.py`) registers APIs by alias with the operations they allow; an agent
names an alias and an operation. Every call is checked, in order: the kernel's grant for
`http.call` (live, per call); the role's entry for the API (`api_not_allowed`); the operation
(`operation_not_allowed`); its path placeholders, query names and body (`argument_invalid`).
The request goes only to the API's declared base URL: path values are percent-encoded so they
cannot leave their segment, redirects are never followed, and proxies are ignored. Output is
shortened to `max_output_bytes`, is untrusted data, and the receipt records it. Errors carry a
class name only. Writes carry an `Idempotency-Key` header derived from the effect key.
"""

import contextlib
import json
from importlib.resources import files
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import JsonValue

from cardea.service.database import Fault
from cardea.service.operations import (
    Handler,
    OperationContext,
    OperationDescriptor,
    OperationRejected,
)
from cardea_http_ops.config import PLACEHOLDER, HttpConfig, load

__all__ = ["Http", "descriptors", "handlers"]

TRUNCATED = "\n[output truncated]"
SCALAR = (str, int, float, bool)


def descriptors() -> tuple[OperationDescriptor, ...]:
    folder = files(__package__) / "descriptors"
    return tuple(
        OperationDescriptor.model_validate_json(entry.read_text())
        for entry in sorted(folder.iterdir(), key=lambda e: e.name)
        if entry.name.endswith(".json")
    )


def invalid(reason: str) -> OperationRejected:
    return OperationRejected(reason, "argument_invalid")


class Http:
    def __init__(self, config: HttpConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.transport = transport

    async def call(
        self, arguments: dict[str, JsonValue], ctx: OperationContext
    ) -> dict[str, JsonValue]:
        alias, name = str(arguments["api"]), str(arguments["operation"])
        role = f"{ctx.group}.{ctx.pool}" if ctx.group and ctx.pool else None
        api = self.config.apis.get(alias)
        if api is None or role is None or role not in api.roles:
            raise OperationRejected("This role may not use that API", "api_not_allowed")
        operation = api.operations.get(name)
        if operation is None:
            raise OperationRejected(
                "That operation is not allowed on this API", "operation_not_allowed"
            )

        values = arguments.get("path") or {}
        query = arguments.get("query") or {}
        body = arguments.get("body")
        if not isinstance(values, dict) or not isinstance(query, dict):
            raise invalid("path and query are objects")
        if set(values) != set(operation.placeholders):
            raise invalid("path needs exactly the operation's placeholders")
        if not set(query) <= set(operation.query):
            raise invalid("query holds a name the operation does not allow")
        if any(not isinstance(v, SCALAR) for v in (*values.values(), *query.values())):
            raise invalid("path and query values are strings, numbers or booleans")
        if (body is not None) and not operation.body:
            raise invalid("this operation takes no body")
        if operation.body and not isinstance(body, dict):
            raise invalid("this operation needs a JSON object body")

        def fill(match: Any) -> str:
            # Percent-encode everything, including "/" and ".", so a value stays in its segment.
            return quote(str(values[match.group(1)]), safe="")

        path = PLACEHOLDER.sub(fill, operation.path)
        if any(segment in (".", "..") for segment in path.split("/")):
            raise invalid("a path value may not be a dot segment")
        url = api.base_url.rstrip("/") + path
        headers = {"Accept": "application/json, text/plain;q=0.5"}
        if operation.method != "GET":
            headers["Idempotency-Key"] = ctx.effect_key
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                follow_redirects=False,
                trust_env=False,
                timeout=float(api.timeout_seconds),
            ) as client:
                response = await client.request(
                    operation.method,
                    url,
                    params={
                        k: str(v).lower() if isinstance(v, bool) else str(v)
                        for k, v in query.items()
                    },
                    json=body if operation.body else None,
                    headers=headers,
                )
        except httpx.HTTPError as error:
            # The API may have acted before failing: leave the effect uncertain.
            raise RuntimeError(f"The HTTP call failed ({type(error).__name__})") from None

        limit = api.max_output_bytes
        raw = response.text
        text, truncated = raw, False
        if len(raw.encode()) > limit:
            text = raw.encode()[: limit - len(TRUNCATED)].decode(errors="ignore") + TRUNCATED
            truncated = True
        output: dict[str, JsonValue] = {
            "api": alias,
            "operation": name,
            "status": response.status_code,
            "ok": response.is_success,
            "text": text,
            "truncated": truncated,
        }
        if not truncated and "json" in response.headers.get("content-type", ""):
            with contextlib.suppress(ValueError):
                output["json"] = json.loads(raw)
        return output


def handlers(http: Http) -> dict[str, Handler]:
    return {"http.call": http.call}


_DEFAULT: Http | None = None


async def call(arguments: dict[str, JsonValue], ctx: OperationContext) -> dict[str, JsonValue]:
    global _DEFAULT
    if _DEFAULT is None:
        try:
            _DEFAULT = Http(load())
        except (Fault, OSError):
            raise OperationRejected(
                "The HTTP configuration is unreadable", "http_config_invalid"
            ) from None
    return await _DEFAULT.call(arguments, ctx)
