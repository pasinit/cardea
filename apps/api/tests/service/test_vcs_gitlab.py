"""The GitLab client of the vcs operations, against an in-process fixture GitLab.

The client answers in GitHub's shapes, so the operations run unchanged; here its calls are
checked against a `httpx.MockTransport` that behaves like the GitLab REST API v4 routes it
uses. The token travels only in `PRIVATE-TOKEN`.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cardea_vcs_ops.config import Repository
from cardea_vcs_ops.credentials import Credential
from cardea_vcs_ops.github import DuplicatePull, GitHub, HostRefused
from cardea_vcs_ops.gitlab import GitLab
from cardea_vcs_ops.ops import Vcs

TOKEN = "glpat-TEST" + "x7Q2" * 6
PROJECT = "/api/v4/projects/team%2Fapp"
EXPIRES = datetime.now(UTC) + timedelta(days=1)
CRED = Credential(token=TOKEN, expires_at=EXPIRES)
HEAD, BASE = "a" * 40, "b" * 40


class FixtureGitLab:
    """One project: merge requests, notes, approvals, statuses and branches."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.mrs: dict[int, dict[str, Any]] = {}
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.approved: dict[int, list[str]] = {}
        self.statuses: dict[str, list[dict[str, Any]]] = {}
        self.branches = {"main": BASE, "agent/x/1": HEAD}
        self.behind: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("PRIVATE-TOKEN") != TOKEN:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        path = request.url.raw_path.decode().split("?")[0]
        assert path.startswith(PROJECT), path
        route = path.removeprefix(PROJECT)
        body = json.loads(request.content) if request.content else {}
        method = request.method
        query = dict(request.url.params)
        if route == "" and method == "GET":
            return httpx.Response(200, json={"default_branch": "main"})
        if route.startswith("/repository/branches/"):
            name = route.removeprefix("/repository/branches/").replace("%2F", "/")
            if name not in self.branches:
                return httpx.Response(404, json={"message": "404 Branch Not Found"})
            if method == "DELETE":
                del self.branches[name]
                return httpx.Response(204)
            return httpx.Response(200, json={"commit": {"id": self.branches[name]}})
        if route == "/repository/compare":
            return httpx.Response(200, json={"commits": [{"id": c} for c in self.behind]})
        if route.startswith("/repository/commits/"):
            return httpx.Response(200, json=self.statuses.get(route.split("/")[3], []))
        if route == "/merge_requests" and method == "POST":
            if any(m["source_branch"] == body["source_branch"] for m in self.mrs.values()):
                return httpx.Response(
                    409, json={"message": ["Another open merge request already exists"]}
                )
            iid = len(self.mrs) + 1
            self.mrs[iid] = {
                "iid": iid,
                "state": "opened",
                "web_url": f"https://gitlab.test/team/app/-/merge_requests/{iid}",
                "title": body["title"],
                "description": body["description"],
                "source_branch": body["source_branch"],
                "target_branch": body["target_branch"],
                "sha": self.branches.get(body["source_branch"], HEAD),
                "diff_refs": {"base_sha": BASE},
                "detailed_merge_status": "mergeable",
                "author": {"username": "reviewer"},
            }
            return httpx.Response(201, json=self.mrs[iid])
        if route == "/merge_requests":
            found = [
                m
                for m in self.mrs.values()
                if m["source_branch"] == query.get("source_branch", m["source_branch"])
            ]
            return httpx.Response(200, json=found)
        parts = route.split("/")
        iid = int(parts[2])
        mr = self.mrs[iid]
        tail = "/".join(parts[3:])
        if tail == "" and method == "GET":
            return httpx.Response(200, json=mr)
        if tail == "" and method == "PUT":
            mr["state"] = "closed"
            return httpx.Response(200, json=mr)
        if tail == "diffs":
            return httpx.Response(
                200,
                json=[
                    {
                        "new_path": "a.txt",
                        "old_path": "a.txt",
                        "new_file": True,
                        "diff": "@@ -0,0 +1,2 @@\n+one\n+two\n",
                    }
                ],
            )
        if tail == "notes" and method == "POST":
            note = {"body": body["body"], "author": {"username": "reviewer"}, "system": False}
            self.notes.setdefault(iid, []).append(note)
            return httpx.Response(201, json=note)
        if tail == "notes":
            return httpx.Response(
                200, json=[{"body": "merged", "system": True}, *self.notes.get(iid, [])]
            )
        if tail == "approve":
            if body.get("sha") != mr["sha"]:
                return httpx.Response(409, json={"message": "SHA does not match HEAD"})
            self.approved.setdefault(iid, []).append("reviewer")
            return httpx.Response(201, json={})
        if tail == "approvals":
            users = [{"user": {"username": u}} for u in self.approved.get(iid, [])]
            return httpx.Response(200, json={"approved_by": users})
        if tail == "merge":
            if body["sha"] != mr["sha"]:
                return httpx.Response(409, json={"message": "SHA does not match HEAD"})
            assert body["squash"] is True
            mr["state"] = "merged"
            return httpx.Response(200, json={"merge_commit_sha": "c" * 40})
        raise AssertionError(f"unexpected {method} {route}")


@pytest.fixture
def gitlab() -> FixtureGitLab:
    return FixtureGitLab()


def repository() -> Repository:
    return Repository(
        owner="team",
        name="app",
        api_url="https://gitlab.test/api/v4",
        git_url="https://gitlab.test/team/app.git",
        provider="gitlab",
    )


def client(fixture: FixtureGitLab) -> GitLab:
    return GitLab(repository(), CRED, httpx.MockTransport(fixture))


def test_open_read_review_merge(gitlab: FixtureGitLab) -> None:
    asyncio.run(_test_open_read_review_merge(gitlab))


async def _test_open_read_review_merge(gitlab: FixtureGitLab) -> None:
    async with client(gitlab) as host:
        pull = await host.create_pull("agent/x/1", "main", "Add a", "Why", draft=False)
        assert pull["number"] == 1 and pull["state"] == "open" and pull["draft"] is False
        assert pull["head"] == {"ref": "agent/x/1", "sha": HEAD}
        assert pull["base"]["ref"] == "main" and pull["mergeable"] is True
        with pytest.raises(DuplicatePull):
            await host.create_pull("agent/x/1", "main", "Add a", "Why", draft=False)
        assert (await host.find_pull("agent/x/1") or {})["number"] == 1
        files = await host.pull_files(1)
        assert files[0]["filename"] == "a.txt" and files[0]["additions"] == 2
        await host.create_comment(1, "hello")
        assert [c["body"] for c in await host.comments(1)] == ["hello"]
        await host.create_review(1, "REQUEST_CHANGES", "fix it", HEAD)
        assert (await host.reviews(1))[0]["state"] == "CHANGES_REQUESTED"
        await host.create_review(1, "APPROVE", "", HEAD)
        reviews = await host.reviews(1)
        assert reviews[-1] == {
            "state": "APPROVED",
            "user": {"login": "reviewer"},
            "body": "",
            "commit_id": HEAD,
        }
        # An approval is pinned to the head it was given at, not to the head now.
        gitlab.mrs[1]["sha"] = "e" * 40
        assert (await host.reviews(1))[-1]["commit_id"] == HEAD
        # An approval made outside this client (no marker) is pinned to nothing.
        gitlab.notes[1] = [n for n in gitlab.notes[1] if "Approved at" not in n["body"]]
        assert (await host.reviews(1))[-1]["commit_id"] is None
        gitlab.mrs[1]["sha"] = HEAD
        with pytest.raises(HostRefused):
            await host.create_review(1, "APPROVE", "", "d" * 40)
        with pytest.raises(HostRefused) as moved:
            await host.merge(1, "d" * 40, "t", "m")
        assert moved.value.status == 409
        merged = await host.merge(1, HEAD, "Add a (#1)", "Why")
        assert merged["sha"] == "c" * 40
        assert (await host.pull(1))["merged"] is True
        assert await host.delete_branch("agent/x/1") is True
        assert await host.delete_branch("agent/x/1") is False


def test_draft_and_close(gitlab: FixtureGitLab) -> None:
    asyncio.run(_test_draft_and_close(gitlab))


async def _test_draft_and_close(gitlab: FixtureGitLab) -> None:
    async with client(gitlab) as host:
        pull = await host.create_pull("agent/x/1", "main", "Add a", "", draft=True)
        assert pull["draft"] is True and pull["title"] == "Add a"
        assert (await host.close_pull(1))["state"] == "closed"


def test_checks_and_compare(gitlab: FixtureGitLab) -> None:
    asyncio.run(_test_checks_and_compare(gitlab))


async def _test_checks_and_compare(gitlab: FixtureGitLab) -> None:
    gitlab.statuses[HEAD] = [
        {"id": 1, "name": "lint", "status": "success"},
        {"id": 2, "name": "test", "status": "failed", "description": "2 tests failed"},
        {"id": 3, "name": "e2e", "status": "running"},
    ]
    gitlab.behind = ["x"]
    async with client(gitlab) as host:
        runs = {r["name"]: r for r in await host.check_runs(HEAD)}
        assert runs["lint"]["conclusion"] == "success"
        assert runs["test"]["conclusion"] == "failure"
        assert runs["e2e"]["status"] == "in_progress"
        notes = await host.annotations(runs["test"]["id"])
        assert notes[0]["message"] == "2 tests failed"
        assert (await host.compare("main", "agent/x/1"))["behind_by"] == 1
        assert (await host.compare("main", "agent/x/1"))["base_commit"]["sha"] == BASE
        assert await host.branch_head("nope") is None
        assert (await host.metadata())["default_branch"] == "main"


def test_token_only_in_the_private_token_header(gitlab: FixtureGitLab) -> None:
    asyncio.run(_test_token_only_in_the_private_token_header(gitlab))


async def _test_token_only_in_the_private_token_header(gitlab: FixtureGitLab) -> None:
    async with client(gitlab) as host:
        await host.create_pull("agent/x/1", "main", "t", "b", draft=False)
        await host.pull(1)
    for request in gitlab.requests:
        assert request.headers["PRIVATE-TOKEN"] == TOKEN
        assert "authorization" not in request.headers
        assert TOKEN not in str(request.url) and TOKEN.encode() not in request.content
    # A refusal carries the host's short message and never the request's headers.
    wrong = Credential(token="wrong-token-x", expires_at=EXPIRES)
    async with GitLab(repository(), wrong, httpx.MockTransport(gitlab)) as host:
        with pytest.raises(HostRefused) as refused:
            await host.pull(1)
    assert "wrong-token-x" not in str(refused.value) and refused.value.status == 401


def test_provider_chooses_the_client() -> None:
    github = Repository(
        owner="team", name="app", api_url="https://api.github.com", git_url="https://x/y.git"
    )
    assert github.provider == "github"
    shell = object.__new__(Vcs)
    shell.transport = None
    assert isinstance(shell.host(github, CRED), GitHub)
    assert isinstance(shell.host(repository(), CRED), GitLab)
