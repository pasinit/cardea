"""Keeping the host's repository mirrors current, kernel-side (ADR-037 amendment).

The mirrors under `/opt/cardea-code/repos` are read-only to every worker and root-owned, so a
push or a pull request only reaches them when the host fetches. The kernel asks the root
helper to do that (`refresh_mirror`): after a successful `vcs.push_branch` or
`vcs.open_change`, and once when `env.try` finds a commit the mirror lacks.
No agent and no worker fetches into a mirror, and no credential leaves the helper.

Refreshes are serialized per repository and rate limited; a failed one is logged and
never raised, because the mirror is only a cache of the repository host.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from collections.abc import Callable
from typing import Any, cast

logger = logging.getLogger("cardea.mirror")

MIN_INTERVAL = 10.0
TIMEOUT = 20.0

# Operations after which the mirror is refreshed, and the argument naming the repository.
AFTER = {"vcs.push_branch": "repository", "vcs.open_change": "repository"}
# Operations retried once, after a refresh, when the commit is not in the mirror.
UNKNOWN_COMMIT = {"env.try": ("repo", "env_commit_unknown")}


class MirrorRefresher:
    def __init__(
        self,
        host: Any,
        *,
        min_interval: float = MIN_INTERVAL,
        timeout: float = TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.min_interval, self.timeout, self.clock = min_interval, timeout, clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}
        self._results: dict[str, tuple[float, dict[str, Any]]] = {}

    def available(self) -> bool:
        return callable(getattr(self.host, "refresh_mirror", None))

    async def refresh(self, alias: str) -> bool:
        """Whether the mirror is fresh after this call: fetched by it or by a concurrent one."""
        if not self.available():
            return False
        lock = self._locks.setdefault(alias, asyncio.Lock())
        waited = lock.locked()
        async with lock:
            if waited:
                # Another caller's fetch finished while this one waited: it covers us.
                return True
            last = self._last.get(alias)
            if last is not None and self.clock() - last < self.min_interval:
                return False
            return bool((await self._fetch(alias)).get("refreshed"))

    async def _fetch(self, alias: str) -> dict[str, Any]:
        """One fetch, under the alias's lock; never raises. Remembers the result."""
        self._last[alias] = self.clock()
        info = getattr(self.host, "refresh_mirror_info", None)
        result: dict[str, Any]
        try:
            if callable(info):
                result = await asyncio.wait_for(asyncio.to_thread(info, alias), self.timeout)
            else:
                done = await asyncio.wait_for(
                    asyncio.to_thread(self.host.refresh_mirror, alias), self.timeout
                )
                result = {"refreshed": bool(done)}
        except TimeoutError:
            result = {"refreshed": False, "code": "timeout"}
        except Exception as error:  # a refresh never fails the call it follows
            logger.warning("mirror refresh of %s failed: %s", alias, type(error).__name__)
            result = {"refreshed": False, "code": "host_unreachable"}
        if not result.get("refreshed"):
            logger.warning("mirror refresh of %s did not complete", alias)
        self._results[alias] = (self.clock(), result)
        return result

    async def refresh_now(self, alias: str) -> dict[str, Any]:
        """The `vcs.refresh` result: a fetch, or inside the rate limit window the last result
        with `cached` and its age. Shares the lock and the window with the other refreshes."""
        lock = self._locks.setdefault(alias, asyncio.Lock())
        async with lock:
            last = self._results.get(alias)
            fresh = last is not None and self.clock() - self._last.get(alias, -1e18) < (
                self.min_interval
            )
            if last is not None and fresh:
                taken, result = last
                return shape(alias, result, cached=True, age=self.clock() - taken)
            if not self.available():
                return shape(alias, {"refreshed": False, "code": "host_unreachable"})
            return shape(alias, await self._fetch(alias))


def shape(
    alias: str, result: dict[str, Any], *, cached: bool = False, age: float = 0.0
) -> dict[str, Any]:
    """The tool's output from the helper's answer: heads only, a short code, no stderr."""
    refs = [
        {"name": str(name), "sha": str(sha)}
        for name, sha in result.get("refs", [])
        if isinstance(name, str) and isinstance(sha, str)
    ]
    total = result.get("refs_total", len(refs))
    output: dict[str, Any] = {
        "repository": alias,
        "refreshed": bool(result.get("refreshed")),
        "cached": cached,
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "refs": refs,
        "truncated": max(0, int(total) - len(refs)) if isinstance(total, int) else 0,
        "changed": [str(name) for name in result.get("changed", [])],
    }
    if cached:
        output["age_seconds"] = round(age)
    code = result.get("code")
    if not output["refreshed"]:
        output["code"] = code if code in CODES else "host_unreachable"
    return output


CODES = frozenset({"host_unreachable", "auth_failed", "timeout"})


def after[Handler: Callable[..., Any]](
    refresher: MirrorRefresher, name: str, handler: Handler
) -> Handler:
    """`handler` followed by a refresh of the mirror, for the operations in `AFTER`."""
    if name not in AFTER:
        return handler
    argument = AFTER[name]

    async def refreshed(arguments: dict[str, Any], context: Any) -> Any:
        output = await handler(arguments, context)
        await refresher.refresh(str(arguments.get(argument)))
        return output

    return cast(Handler, refreshed)


def lazy(refresher: MirrorRefresher, name: str) -> Any:
    """For `confined_handler`'s `on_rejected`: refresh when the commit is unknown, and say
    whether to run the call once more."""
    if name not in UNKNOWN_COMMIT:
        return None
    argument, code = UNKNOWN_COMMIT[name]

    async def again(arguments: dict[str, Any], rejected: Any) -> bool:
        if getattr(rejected, "code", None) != code:
            return False
        return await refresher.refresh(str(arguments.get(argument)))

    return again


# `vcs.refresh`: the mediated fetch, run by the kernel with its own helper (no worker, no
# credential in any argument or output).

REFRESH = "vcs.refresh"

REFRESH_TOOL: dict[str, Any] = {
    "name": REFRESH,
    "title": "Fetch the host mirror now",
    "description": (
        "Fetch the repository host's branch heads into the host mirror now, so a new push or "
        "pull request is visible to env.try and reads. Read-only, rate limited to one fetch "
        "per 10 seconds per repository (inside it the last result returns with cached: true). "
        "Takes only the repository alias. Needs repo:<alias>."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"repository": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,63}$"}},
        "required": ["repository"],
    },
    "outputSchema": {
        "type": "object",
        "properties": {
            "repository": {"type": "string"},
            "refreshed": {"type": "boolean"},
            "cached": {"type": "boolean"},
            "age_seconds": {"type": "integer"},
            "at": {"type": "string"},
            "code": {"enum": sorted(CODES)},
            "refs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "sha": {"type": "string"}},
                    "required": ["name", "sha"],
                },
            },
            "truncated": {"type": "integer"},
            "changed": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["repository", "refreshed", "cached", "at", "refs", "truncated", "changed"],
    },
}


def descriptors() -> tuple[Any, ...]:
    from cardea.service.operations import OperationDescriptor

    return (
        OperationDescriptor.model_validate(
            {
                "tool": REFRESH_TOOL,
                "cardea": {
                    "version": 1,
                    "effect": "read",
                    "handler": "cardea.builtin.vcs-refresh",
                    "timeout_seconds": 60,
                    "resource": {"grant": "repo", "argument": "/repository"},
                },
            },
            context={"builtin": True},
        ),
    )


def refresh_handler(refresher: MirrorRefresher) -> Any:
    async def handler(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return await refresher.refresh_now(str(arguments["repository"]))

    return handler
