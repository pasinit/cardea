"""The kernel keeps the host's repository mirror current (no more env_commit_unknown)."""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from cardea.hosts import launcher
from cardea.service import mirror
from cardea.service.operations import OperationRejected


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class Host:
    def __init__(self, results: list[Any]) -> None:
        self.results = results
        self.calls: list[str] = []

    def refresh_mirror(self, alias: str) -> bool:
        self.calls.append(alias)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return bool(result)


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def test_refresh_is_rate_limited_per_repository() -> None:
    clock, host = Clock(), Host([True, True, True])
    refresher = mirror.MirrorRefresher(host, clock=clock)
    assert asyncio.run(refresher.refresh("cardea")) is True
    assert asyncio.run(refresher.refresh("cardea")) is False  # inside the interval
    assert asyncio.run(refresher.refresh("other")) is True  # another repository
    clock.now += 6
    assert asyncio.run(refresher.refresh("cardea")) is True
    assert host.calls == ["cardea", "other", "cardea"]


def test_a_failed_refresh_is_not_raised() -> None:
    refresher = mirror.MirrorRefresher(Host([OSError("boom"), False]), clock=Clock())
    assert asyncio.run(refresher.refresh("cardea")) is False
    refresher.min_interval = 0
    assert asyncio.run(refresher.refresh("cardea")) is False


def test_a_host_without_refresh_does_nothing() -> None:
    assert asyncio.run(mirror.MirrorRefresher(object()).refresh("cardea")) is False


def test_push_and_open_change_refresh_after_success_only() -> None:
    host = Host([True, True])
    refresher = mirror.MirrorRefresher(host, min_interval=0)

    async def ok(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"done": True}

    async def refused(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        raise OperationRejected("no", "push_rejected")

    wrapped = mirror.after(refresher, "vcs.push_branch", ok)
    assert asyncio.run(wrapped({"repository": "cardea"}, None)) == {"done": True}
    with pytest.raises(OperationRejected):
        asyncio.run(mirror.after(refresher, "vcs.open_change", refused)({"repository": "c"}, None))
    assert host.calls == ["cardea"]
    assert mirror.after(refresher, "env.try", ok) is ok


def test_an_unknown_commit_asks_for_one_refresh_and_a_rerun() -> None:
    host = Host([True])
    again = mirror.lazy(mirror.MirrorRefresher(host, min_interval=0), "env.try")
    unknown = OperationRejected("x", "env_commit_unknown")
    assert asyncio.run(again({"repo": "cardea"}, OperationRejected("x", "env_invalid"))) is False
    assert host.calls == []
    assert asyncio.run(again({"repo": "cardea"}, unknown)) is True
    assert host.calls == ["cardea"]
    assert mirror.lazy(mirror.MirrorRefresher(host), "vcs.merge") is None


def test_the_helper_fetches_the_host_heads_into_the_mirror(tmp_path: Path) -> None:
    # A local bare repository stands in for the repository host.
    origin, mirrors = tmp_path / "origin.git", tmp_path / "repos"
    mirrors.mkdir()
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "--quiet", str(origin), str(work))
    (work / "a").write_text("1\n")
    git(work, "add", "a")
    git(work, "commit", "--quiet", "-m", "one")
    git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    mirror_dir = mirrors / "cardea.git"
    git(tmp_path, "clone", "--quiet", "--mirror", str(origin), str(mirror_dir))
    registry = tmp_path / "repositories.json"
    registry.write_text(
        json.dumps(
            {"repositories": {"cardea": {"source": str(mirror_dir), "git_url": str(origin)}}}
        )
    )
    registry.chmod(0o644)
    owner = os.geteuid()

    (work / "a").write_text("2\n")
    git(work, "commit", "--quiet", "-am", "two")
    git(work, "push", "--quiet", "origin", "HEAD:refs/heads/agent/dev-team/rec-1-1")
    head = git(work, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        git(mirror_dir, "cat-file", "-e", head)
    done = launcher.refresh_mirror("cardea", registry, mirrors, owner)
    assert done == {"refreshed": True}
    git(mirror_dir, "cat-file", "-e", head)
    # The request names an alias, never a path or a URL; unknown aliases are refused.
    with pytest.raises(launcher.Rejected):
        launcher.refresh_mirror("nope", registry, mirrors, owner)
    with pytest.raises(launcher.Rejected):
        launcher.handle({"action": "refresh_mirror", "alias": "../x"})
    with pytest.raises(launcher.Rejected):
        launcher.handle({"action": "refresh_mirror", "alias": "cardea", "url": "x"})
    # An unreachable host leaves the mirror stale: not an error.
    gone = {"source": str(mirror_dir), "git_url": str(tmp_path / "gone")}
    registry.write_text(json.dumps({"repositories": {"cardea": gone}}))
    assert launcher.refresh_mirror("cardea", registry, mirrors, owner) == {"refreshed": False}
