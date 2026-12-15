"""The Bitbucket Cloud REST calls the vcs operations need, answering in GitHub's shapes.

`Bitbucket` has the same methods as `cardea_vcs_ops.github.GitHub` (as `gitlab.GitLab`
does), so every operation runs unchanged behind the same grants, gates and receipts. `owner`
is the workspace and `name` the repository slug. The credential (a repository or workspace
access token) travels in the `Authorization: Bearer` header and nowhere else; no argument of
a call can name a host, a repository or a token.

Errors follow `github.py`: a 4xx answer is a `HostRefused` (nothing changed), a duplicate
pull request is a `DuplicatePull`, anything else propagates as an effect in doubt.

Notes for the owner: Bitbucket's approval is not bound to a commit. This client pins it
with a marker comment it posts at the head it approved, so an approval without one never
counts for the current head; turn on "reset approvals on push" in the repository as well.
Bitbucket's merge call takes no expected head, so the client checks the head just before
merging. Branch rules have no equivalent here: `vcs.check_repository` sees none.
"""

from typing import Any
from urllib.parse import quote

import httpx

from cardea_vcs_ops.config import Repository
from cardea_vcs_ops.credentials import Credential
from cardea_vcs_ops.github import MAX_PAGES, PAGE, DuplicatePull, HostRefused

APPROVED_AT = "Approved at head "
REQUEST_CHANGES = "[changes requested] "
_STATUS = {
    "SUCCESSFUL": ("completed", "success"),
    "FAILED": ("completed", "failure"),
    "STOPPED": ("completed", "cancelled"),
    "INPROGRESS": ("in_progress", None),
}


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase[:120]
    message = ""
    if isinstance(body, dict):
        error = body.get("error")
        message = str(error.get("message", "")) if isinstance(error, dict) else str(error or "")
    return " ".join(message.split())[:200]


def _login(user: object) -> dict[str, str]:
    if not isinstance(user, dict):
        return {"login": ""}
    return {"login": str(user.get("nickname") or user.get("display_name") or "")}


def _split_patches(raw: str) -> dict[str, str]:
    """The unified diff text of each file, keyed by its new path."""
    patches: dict[str, str] = {}
    for chunk in ("\n" + raw).split("\ndiff --git ")[1:]:
        head, _, rest = chunk.partition("\n@@")
        if not rest:
            continue
        path = head.split("\n", 1)[0].split(" b/")[-1].strip()
        patches[path] = "@@" + rest
    return patches


class Bitbucket:
    def __init__(
        self,
        repository: Repository,
        credential: Credential,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repository = repository
        self._notes: dict[int, list[dict[str, Any]]] = {}
        self._client = httpx.AsyncClient(
            base_url=repository.api_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {credential.token}",
                "User-Agent": "cardea-vcs-ops",
            },
            transport=transport,
            timeout=30.0,
        )

    async def __aenter__(self) -> "Bitbucket":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    @property
    def _base(self) -> str:
        return (
            f"/repositories/{quote(self.repository.owner, safe='')}"
            f"/{quote(self.repository.name, safe='')}"
        )

    async def _request(
        self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any
    ) -> httpx.Response:
        response = await self._client.request(method, self._base + path, **kwargs)
        if response.status_code == 404 and missing_ok:
            return response
        if 400 <= response.status_code < 500:
            reason = _reason(response)
            if response.status_code == 400 and "already" in reason.lower():
                raise DuplicatePull(409, reason)
            raise HostRefused(response.status_code, reason)
        if response.status_code >= 500:
            response.raise_for_status()
        return response

    async def _list(self, path: str, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            response = await self._request(
                "GET", path, params={**params, "pagelen": PAGE, "page": page}
            )
            body = response.json()
            found.extend(body.get("values", []))
            if not body.get("next"):
                break
        return found

    # Shapes

    @staticmethod
    def _pull(pr: dict[str, Any]) -> dict[str, Any]:
        state = str(pr.get("state", ""))
        source = pr.get("source") or {}
        dest = pr.get("destination") or {}
        return {
            "number": int(pr["id"]),
            "html_url": ((pr.get("links") or {}).get("html") or {}).get("href", ""),
            "state": "open" if state == "OPEN" else "closed",
            "merged": state == "MERGED",
            "draft": bool(pr.get("draft")),
            # Bitbucket does not say; the merge call reports a conflict itself.
            "mergeable": None if state == "OPEN" else False,
            "title": str(pr.get("title") or ""),
            "body": pr.get("description") or "",
            "user": _login(pr.get("author")),
            "head": {
                "ref": (source.get("branch") or {}).get("name"),
                "sha": (source.get("commit") or {}).get("hash"),
            },
            "base": {
                "ref": (dest.get("branch") or {}).get("name"),
                "sha": (dest.get("commit") or {}).get("hash") or "",
            },
        }

    # Git refs, repository

    async def branch_head(self, branch: str) -> str | None:
        response = await self._request(
            "GET", f"/refs/branches/{quote(branch, safe='')}", missing_ok=True
        )
        if response.status_code == 404:
            return None
        return str(response.json()["target"]["hash"])

    async def metadata(self) -> dict[str, Any]:
        response = await self._client.request("GET", self._base)
        if 400 <= response.status_code < 500:
            raise HostRefused(response.status_code, _reason(response))
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        result["default_branch"] = (result.get("mainbranch") or {}).get("name")
        return result

    async def branch_rules(self, branch: str) -> list[dict[str, Any]]:
        return []

    # Pull requests

    async def create_pull(
        self, head: str, base: str, title: str, body: str, draft: bool
    ) -> dict[str, Any]:
        existing = await self.find_pull(head)
        if existing is not None and existing["state"] == "open":
            raise DuplicatePull(409, "a pull request for this branch is already open")
        response = await self._request(
            "POST",
            "/pullrequests",
            json={
                "title": title,
                "description": body,
                "draft": draft,
                "source": {"branch": {"name": head}},
                "destination": {"branch": {"name": base}},
            },
        )
        return self._pull(response.json())

    async def find_pull(self, head: str) -> dict[str, Any] | None:
        query = f'source.branch.name="{head}"'
        response = await self._request(
            "GET", "/pullrequests", params={"q": query, "state": ["OPEN", "MERGED", "DECLINED"]}
        )
        found = [
            p
            for p in response.json().get("values", [])
            if (p.get("source", {}).get("branch") or {}).get("name") == head
        ]
        return self._pull(found[0]) if found else None

    async def open_pulls(self, limit: int) -> list[dict[str, Any]]:
        response = await self._request(
            "GET",
            "/pullrequests",
            params={"state": "OPEN", "sort": "-created_on", "pagelen": min(limit, PAGE)},
        )
        return [self._pull(p) for p in response.json().get("values", [])][:limit]

    async def pull(self, number: int) -> dict[str, Any]:
        response = await self._request("GET", f"/pullrequests/{number}")
        return self._pull(response.json())

    async def close_pull(self, number: int) -> dict[str, Any]:
        response = await self._request("POST", f"/pullrequests/{number}/decline")
        return self._pull(response.json())

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        raw = await self._request("GET", f"/pullrequests/{number}/diff")
        patches = _split_patches(raw.text)
        files = []
        for f in await self._list(f"/pullrequests/{number}/diffstat"):
            new = (f.get("new") or {}).get("path")
            old = (f.get("old") or {}).get("path")
            path = new or old
            status = str(f.get("status", "modified"))
            entry: dict[str, Any] = {
                "filename": path,
                "status": status if status in {"added", "removed", "renamed"} else "modified",
                "additions": int(f.get("lines_added", 0)),
                "deletions": int(f.get("lines_removed", 0)),
            }
            if path in patches:
                entry["patch"] = patches[path]
            if status == "renamed":
                entry["previous_filename"] = old
            files.append(entry)
        return files

    # Comments and approvals

    async def create_comment(self, number: int, body: str) -> dict[str, Any]:
        response = await self._request(
            "POST", f"/pullrequests/{number}/comments", json={"content": {"raw": body}}
        )
        result: dict[str, Any] = response.json()
        return result

    async def _human_notes(self, number: int) -> list[dict[str, Any]]:
        notes = await self._list(f"/pullrequests/{number}/comments", sort="created_on")
        return [
            {
                "author": n.get("user"),
                "body": str((n.get("content") or {}).get("raw", "")),
            }
            for n in notes
            if not n.get("deleted")
        ]

    async def comments(self, number: int) -> list[dict[str, Any]]:
        return await self._human_notes(number)

    async def create_review(
        self, number: int, event: str, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        """APPROVE is an approval plus a marker note pinning it to `commit_id`; the other
        events are notes (a request for changes is marked in the text)."""
        if event == "APPROVE":
            await self._request("POST", f"/pullrequests/{number}/approve")
            marker = f"{APPROVED_AT}{commit_id}" if commit_id else ""
            text = "\n\n".join(t for t in (marker, body) if t)
            if text:
                await self.create_comment(number, text)
            return {"state": "APPROVED", "commit_id": commit_id}
        text = (REQUEST_CHANGES if event == "REQUEST_CHANGES" else "") + body
        await self.create_comment(number, text)
        return {"state": event, "commit_id": commit_id}

    async def reviews(self, number: int) -> list[dict[str, Any]]:
        """Requests for changes (marked notes), then current approvals, each pinned by the
        marker note its account posted; an approval without one has commit_id None."""
        notes = await self._human_notes(number)
        reviews: list[dict[str, Any]] = [
            {
                "state": "CHANGES_REQUESTED",
                "user": _login(n.get("author")),
                "body": n["body"].removeprefix(REQUEST_CHANGES),
                "commit_id": None,
            }
            for n in notes
            if n["body"].startswith(REQUEST_CHANGES)
        ]
        pinned: dict[str, str] = {}
        for n in notes:
            if n["body"].startswith(APPROVED_AT):
                pinned[_login(n.get("author"))["login"]] = n["body"][len(APPROVED_AT) :].split()[0]
        response = await self._request("GET", f"/pullrequests/{number}")
        for p in response.json().get("participants", []):
            if p.get("approved"):
                login = _login(p.get("user"))
                reviews.append(
                    {
                        "state": "APPROVED",
                        "user": login,
                        "body": "",
                        "commit_id": pinned.get(login["login"]),
                    }
                )
        return reviews

    # Checks and merging

    async def check_runs(self, sha: str) -> list[dict[str, Any]]:
        runs = []
        for s in await self._list(f"/commit/{quote(sha)}/statuses"):
            status, conclusion = _STATUS.get(str(s.get("state")), ("queued", None))
            name = str(s.get("name") or s.get("key") or "")
            run: dict[str, Any] = {
                "id": s.get("key"),
                "name": name,
                "status": status,
                "conclusion": conclusion,
                "html_url": s.get("url") or "",
            }
            if conclusion == "failure" and s.get("description"):
                self._notes[hash(str(s.get("key")))] = [
                    {
                        "annotation_level": "failure",
                        "title": name,
                        "message": str(s["description"]),
                    }
                ]
                run["id"] = hash(str(s.get("key")))
                run["output"] = {"annotations_count": 1}
            runs.append(run)
        return runs

    async def annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return self._notes.get(int(check_run_id), [])

    async def compare(self, base: str, head: str) -> dict[str, Any]:
        """`behind_by` counts the commits of `base` that `head` lacks."""
        commits = await self._list(f"/commits/{quote(base, safe='')}", exclude=head)
        sha = await self.branch_head(base)
        return {"behind_by": len(commits), "base_commit": {"sha": sha or ""}}

    async def merge(self, number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        """Squash-merge only if the head is still `sha` (checked just before; the merge call
        itself takes no expected head)."""
        current = (await self.pull(number))["head"]["sha"]
        if current != sha:
            raise HostRefused(409, "the head moved since it was approved")
        response = await self._request(
            "POST",
            f"/pullrequests/{number}/merge",
            json={
                "type": "pullrequest",
                "merge_strategy": "squash",
                "message": f"{title}\n\n{message}".strip(),
                "close_source_branch": False,
            },
        )
        done = response.json()
        return {"sha": (done.get("merge_commit") or {}).get("hash") or ""}

    async def delete_branch(self, branch: str) -> bool:
        response = await self._request(
            "DELETE", f"/refs/branches/{quote(branch, safe='')}", missing_ok=True
        )
        return response.status_code != 404
