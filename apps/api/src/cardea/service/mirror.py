"""Keeping the host's repository mirrors current, kernel-side (ADR-037 amendment).

The mirrors under `/opt/cardea-code/repos` are read-only to every worker and root-owned, so a
push or a pull request only reaches them when the host fetches. The kernel asks the root
helper to do that (`refresh_mirror`): after a successful `vcs.push_branch` or
`vcs.open_change`, and once when `env.try` or `code.session` find a commit the mirror lacks.
No agent and no worker fetches into a mirror, and no credential leaves the helper.

Refreshes are serialized per repository and rate limited; a failed one is logged and
never raised, because the mirror is only a cache of the repository host.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar, cast

Handler = TypeVar("Handler", bound=Callable[..., Any])

logger = logging.getLogger("cardea.mirror")

MIN_INTERVAL = 5.0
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
            self._last[alias] = self.clock()
            try:
                done = await asyncio.wait_for(
                    asyncio.to_thread(self.host.refresh_mirror, alias), self.timeout
                )
            except Exception as error:  # a refresh never fails the call it follows
                logger.warning("mirror refresh of %s failed: %s", alias, type(error).__name__)
                return False
            if not done:
                logger.warning("mirror refresh of %s did not complete", alias)
            return bool(done)


def after(refresher: MirrorRefresher, name: str, handler: Handler) -> Handler:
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
