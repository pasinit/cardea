"""The Bitbucket client of the vcs operations, against an in-process fixture Bitbucket Cloud.

The client answers in GitHub's shapes; its calls are checked against a `httpx.MockTransport`
that behaves like the Bitbucket 2.0 routes it uses. The token travels only as a Bearer.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cardea_vcs_ops.bitbucket import Bitbucket
from cardea_vcs_ops.config import Repository
from cardea_vcs_ops.credentials import Credential
from cardea_vcs_ops.github import DuplicatePull, GitHub, HostRefused
from cardea_vcs_ops.gitlab import GitLab
from cardea_vcs_ops.ops import Vcs

TOKEN = "bbat-TEST" + "x7Q2" * 6
REPO = "/2.0/repositories/team/app"
CRED = Credential(token=TOKEN, expires_at=datetime.now(UTC) + timedelta(days=1))
HEAD, BASE = "a" * 40, "b" * 40
DIFF = (
    "diff --git a/a.txt b/a.txt\nnew file mode 100644\n--- /dev/null\n+++ b/a.txt\n"
    "@@ -0,0 +1,2 @@\n+one\n+two\n"
)


class FixtureBitbucket:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.prs: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.approved: dict[int, bool] = {}
        self.statuses: dict[str, list[dict[str, Any]]] = {}
        self.branches = {"main": BASE, "agent/x/1": HEAD}
        self.behind: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})
        path = request.url.raw_path.decode().split("?")[0]
        assert path.startswith(REPO), path
        route = path.removeprefix(REPO)
        body = json.loads(request.content) if request.content else {}
        method = request.method
        query = dict(request.url.params)
        if route == "" and method == "GET":
            return httpx.Response(200, json={"mainbranch": {"name": "main"}})
        if route.startswith("/refs/branches/"):
            name = route.removeprefix("/refs/branches/").replace("%2F", "/")
            if name not in self.branches:
                return httpx.Response(404, json={"error": {"message": "No branch"}})
            if method == "DELETE":
                del self.branches[name]
                return httpx.Response(204)
            return httpx.Response(200, json={"target": {"hash": self.branches[name]}})
        if route.startswith("/commits/"):
            assert query["exclude"] == HEAD
            return httpx.Response(200, json={"values": [{"hash": c} for c in self.behind]})
        if route.startswith("/commit/"):
            return httpx.Response(200, json={"values": self.statuses.get(route.split("/")[2], [])})
        if route == "/pullrequests" and method == "POST":
            iid = len(self.prs) + 1
            self.prs[iid] = {
                "id": iid,
                "state": "OPEN",
                "links": {"html": {"href": f"https://bb.test/team/app/pull-requests/{iid}"}},
                "title": body["title"],
                "description": body["description"],
                "draft": body["draft"],
                "source": {
                    "branch": body["source"]["branch"],
                    "commit": {"hash": self.branches.get(body["source"]["branch"]["name"], HEAD)},
                },
                "destination": {"branch": body["destination"]["branch"], "commit": {"hash": BASE}},
                "author": {"nickname": "author"},
                "participants": [],
            }
            return httpx.Response(201, json=self.prs[iid])
        if route == "/pullrequests":
            return httpx.Response(200, json={"values": list(self.prs.values())})
        parts = route.split("/")
        iid = int(parts[2])
        pr = self.prs[iid]
        tail = "/".join(parts[3:])
        if tail == "":
            pr["participants"] = (
                [{"user": {"nickname": "reviewer"}, "approved": True}]
                if self.approved.get(iid)
                else []
            )
            return httpx.Response(200, json=pr)
        if tail == "decline":
            pr["state"] = "DECLINED"
            return httpx.Response(200, json=pr)
        if tail == "diff":
            return httpx.Response(200, text=DIFF)
        if tail == "diffstat":
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "status": "added",
                            "lines_added": 2,
                            "lines_removed": 0,
                            "new": {"path": "a.txt"},
                            "old": None,
                        }
                    ]
                },
            )
        if tail == "comments" and method == "POST":
            note = {"content": {"raw": body["content"]["raw"]}, "user": {"nickname": "reviewer"}}
            self.comments.setdefault(iid, []).append(note)
            return httpx.Response(201, json=note)
        if tail == "comments":
            return httpx.Response(200, json={"values": self.comments.get(iid, [])})
        if tail == "approve":
            self.approved[iid] = True
            return httpx.Response(200, json={})
        if tail == "merge":
            assert body["merge_strategy"] == "squash"
            pr["state"] = "MERGED"
            return httpx.Response(200, json={"merge_commit": {"hash": "c" * 40}})
        raise AssertionError(f"unexpected {method} {route}")


@pytest.fixture
def bb() -> FixtureBitbucket:
    return FixtureBitbucket()


def repository() -> Repository:
    return Repository(
        owner="team",
        name="app",
        api_url="https://api.bitbucket.test/2.0",
        git_url="https://bb.test/team/app.git",
        provider="bitbucket",
    )


def client(fixture: FixtureBitbucket) -> Bitbucket:
    return Bitbucket(repository(), CRED, httpx.MockTransport(fixture))


def test_open_read_review_merge(bb: FixtureBitbucket) -> None:
    asyncio.run(_open_read_review_merge(bb))


async def _open_read_review_merge(bb: FixtureBitbucket) -> None:
    async with client(bb) as host:
        assert await host.branch_head("agent/x/1") == HEAD
        assert await host.branch_head("nope") is None
        assert (await host.metadata())["default_branch"] == "main"
        pull = await host.create_pull("agent/x/1", "main", "Title", "Body", False)
        assert pull["number"] == 1 and pull["state"] == "open" and pull["head"]["sha"] == HEAD
        with pytest.raises(DuplicatePull):
            await host.create_pull("agent/x/1", "main", "Title", "Body", False)
        found = await host.find_pull("agent/x/1")
        assert found is not None and found["number"] == 1
        assert [p["number"] for p in await host.open_pulls(5)] == [1]
        files = await host.pull_files(1)
        assert files[0]["filename"] == "a.txt" and files[0]["additions"] == 2
        assert files[0]["patch"].startswith("@@ -0,0 +1,2 @@")
        await host.create_review(1, "REQUEST_CHANGES", "fix it", HEAD)
        reviews = await host.reviews(1)
        assert [r["state"] for r in reviews] == ["CHANGES_REQUESTED"]
        await host.create_review(1, "APPROVE", "ok", HEAD)
        reviews = await host.reviews(1)
        assert reviews[-1] == {
            "state": "APPROVED",
            "user": {"login": "reviewer"},
            "body": "",
            "commit_id": HEAD,
        }
        await host.create_comment(1, "hello")
        assert len(await host.comments(1)) == 3
        merged = await host.merge(1, HEAD, "Title (#1)", "Body")
        assert merged == {"sha": "c" * 40}
        assert (await host.pull(1))["merged"] is True


def test_unpinned_approval_never_counts_for_the_head(bb: FixtureBitbucket) -> None:
    async def run() -> None:
        async with client(bb) as host:
            await host.create_pull("agent/x/1", "main", "T", "B", False)
            bb.approved[1] = True  # approved on the host without the client's marker
            reviews = await host.reviews(1)
            assert reviews[0]["state"] == "APPROVED" and reviews[0]["commit_id"] is None

    asyncio.run(run())


def test_merge_refuses_a_moved_head_and_close(bb: FixtureBitbucket) -> None:
    async def run() -> None:
        async with client(bb) as host:
            await host.create_pull("agent/x/1", "main", "T", "B", True)
            assert (await host.pull(1))["draft"] is True
            with pytest.raises(HostRefused):
                await host.merge(1, "d" * 40, "T", "B")
            assert (await host.close_pull(1))["state"] == "closed"

    asyncio.run(run())


def test_checks_and_compare(bb: FixtureBitbucket) -> None:
    bb.statuses[HEAD] = [
        {"key": "py", "name": "python", "state": "SUCCESSFUL", "url": "https://ci/1"},
        {"key": "pk", "name": "pkg", "state": "FAILED", "description": "3 tests failed"},
        {"key": "x", "name": "slow", "state": "INPROGRESS"},
    ]
    bb.behind = ["e" * 40, "f" * 40]

    async def run() -> None:
        async with client(bb) as host:
            runs = await host.check_runs(HEAD)
            assert [(r["name"], r["status"], r["conclusion"]) for r in runs] == [
                ("python", "completed", "success"),
                ("pkg", "completed", "failure"),
                ("slow", "in_progress", None),
            ]
            notes = await host.annotations(runs[1]["id"])
            assert notes[0]["message"] == "3 tests failed"
            behind = await host.compare("main", HEAD)
            assert behind == {"behind_by": 2, "base_commit": {"sha": BASE}}
            assert await host.delete_branch("agent/x/1") is True
            assert await host.delete_branch("agent/x/1") is False

    asyncio.run(run())


def test_token_only_in_the_authorization_header(bb: FixtureBitbucket) -> None:
    async def run() -> None:
        async with client(bb) as host:
            await host.create_pull("agent/x/1", "main", "T", "B", False)
            await host.reviews(1)
        bad = Bitbucket(
            repository(),
            Credential(token="wrong", expires_at=CRED.expires_at),
            httpx.MockTransport(bb),
        )
        async with bad as host:
            with pytest.raises(HostRefused):
                await host.pull(1)

    asyncio.run(run())
    for r in bb.requests:
        assert TOKEN not in str(r.url) and TOKEN not in r.content.decode()


def test_provider_chooses_the_client() -> None:
    shell = object.__new__(Vcs)
    shell.transport = None
    assert isinstance(shell.host(repository(), CRED), Bitbucket)
    other = repository().model_copy(update={"provider": "gitlab"})
    assert isinstance(shell.host(other, CRED), GitLab)
    github = repository().model_copy(update={"provider": "github"})
    assert type(shell.host(github, CRED)) is GitHub
