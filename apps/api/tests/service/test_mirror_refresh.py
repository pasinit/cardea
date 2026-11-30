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
    clock.now += 11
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
    assert done["refreshed"] is True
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


class InfoHost:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.results = results
        self.calls = 0

    def refresh_mirror(self, alias: str) -> bool:
        return bool(self.refresh_mirror_info(alias).get("refreshed"))

    def refresh_mirror_info(self, alias: str) -> dict[str, Any]:
        self.calls += 1
        return self.results.pop(0)


def test_vcs_refresh_lists_heads_and_is_cached_inside_the_window() -> None:
    clock = Clock()
    host = InfoHost(
        [{"refreshed": True, "refs": [["main", "a" * 40]], "refs_total": 3, "changed": ["main"]}]
    )
    refresher = mirror.MirrorRefresher(host, clock=clock)
    first = asyncio.run(refresher.refresh_now("cardea"))
    assert first["refreshed"] and not first["cached"]
    assert first["refs"] == [{"name": "main", "sha": "a" * 40}]
    assert first["truncated"] == 2 and first["changed"] == ["main"]
    clock.now += 3
    second = asyncio.run(refresher.refresh_now("cardea"))
    assert second["cached"] is True and second["age_seconds"] == 3 and host.calls == 1
    assert second["refs"] == first["refs"]


def test_vcs_refresh_failure_is_a_short_code() -> None:
    host = InfoHost([{"refreshed": False, "code": "https://user:secret@host/x"}])
    result = asyncio.run(mirror.MirrorRefresher(host, clock=Clock()).refresh_now("cardea"))
    assert result["refreshed"] is False and result["code"] == "host_unreachable"
    assert "secret" not in str(result)


def test_vcs_refresh_without_a_host_reports_a_code() -> None:
    result = asyncio.run(mirror.MirrorRefresher(None).refresh_now("cardea"))
    assert result["refreshed"] is False and result["code"] == "host_unreachable"


def test_vcs_refresh_descriptor_needs_the_repo_grant() -> None:
    (descriptor,) = mirror.descriptors()
    assert descriptor.name == "vcs.refresh" and descriptor.cardea.effect == "read"
    assert descriptor.cardea.resource is not None
    assert descriptor.cardea.resource.grant == "repo"


def test_helper_returns_refs_and_changed(tmp_path: Path) -> None:
    mirrors = tmp_path / "mirrors"
    mirrors.mkdir()
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "main")
    (origin / "f").write_text("1")
    git(origin, "add", "f")
    git(origin, "commit", "-m", "one")
    mirror_dir = mirrors / "cardea.git"
    git(tmp_path, "init", "--bare", str(mirror_dir))
    registry = tmp_path / "repos.json"
    entry = {"source": str(mirror_dir), "git_url": str(origin)}
    registry.write_text(json.dumps({"repositories": {"cardea": entry}}))
    registry.chmod(0o644)
    result = launcher.refresh_mirror("cardea", registry, mirrors, os.getuid())
    assert result["refreshed"] is True and result["changed"] == ["main"]
    assert [name for name, _ in result["refs"]] == ["main"]
    again = launcher.refresh_mirror("cardea", registry, mirrors, os.getuid())
    assert again["changed"] == []
