"""The GitLab REST calls the vcs operations need, answering in GitHub's shapes.

`GitLab` has the same methods as `cardea_vcs_ops.github.GitHub`, so every operation (open,
read, review, merge) runs unchanged behind the same grants, gates and receipts. Merge
requests are returned as pull requests (`number` is the project-scoped `iid`), approvals
as reviews, commit statuses as check runs. The credential travels in the `PRIVATE-TOKEN`
header and nowhere else; no argument of a call can name a host, a project or a token.

Errors follow `github.py`: a 4xx answer is a `HostRefused` (nothing changed), a duplicate
merge request is a `DuplicatePull`, anything else propagates as an effect in doubt.

Notes for the owner: GitLab binds an approval to a head only through the `sha` the
approval is posted with (this client always sends it) and, for later pushes, the project's
"remove approvals on push" setting. Branch rules (rulesets) have no GitLab equivalent here:
`vcs.check_repository` sees none.
"""

from typing import Any
from urllib.parse import quote

import httpx

from cardea_vcs_ops.config import Repository
from cardea_vcs_ops.credentials import Credential
from cardea_vcs_ops.github import MAX_PAGES, PAGE, DuplicatePull, HostRefused

DRAFT = "Draft: "
APPROVED_AT = "Approved at head "
REQUEST_CHANGES = "[changes requested] "
_STATUS = {
    "success": ("completed", "success"),
    "failed": ("completed", "failure"),
    "canceled": ("completed", "cancelled"),
    "skipped": ("completed", "skipped"),
    "manual": ("completed", "action_required"),
    "running": ("in_progress", None),
}


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase[:120]
    message = ""
    if isinstance(body, dict):
        message = str(body.get("message") or body.get("error") or "")
    return " ".join(message.split())[:200]


def _login(user: object) -> dict[str, str]:
    return {"login": str((user or {}).get("username", "")) if isinstance(user, dict) else ""}


class GitLab:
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
            headers={"PRIVATE-TOKEN": credential.token, "User-Agent": "cardea-vcs-ops"},
            transport=transport,
            timeout=30.0,
        )

    async def __aenter__(self) -> "GitLab":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    @property
    def _base(self) -> str:
        path = f"{self.repository.owner}/{self.repository.name}"
        return f"/projects/{quote(path, safe='')}"

    async def _request(
        self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any
    ) -> httpx.Response:
        response = await self._client.request(method, self._base + path, **kwargs)
        if response.status_code == 404 and missing_ok:
            return response
        if 400 <= response.status_code < 500:
            reason = _reason(response)
            if response.status_code == 409 and "already exists" in reason.lower():
                raise DuplicatePull(409, reason)
            raise HostRefused(response.status_code, reason)
        if response.status_code >= 500:
            response.raise_for_status()
        return response

    async def _list(self, path: str, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            response = await self._request(
                "GET", path, params={**params, "per_page": PAGE, "page": page}
            )
            items = response.json()
            found.extend(items)
            if len(items) < PAGE:
                break
        return found

    # Shapes

    @staticmethod
    def _pull(mr: dict[str, Any]) -> dict[str, Any]:
        state = str(mr.get("state", ""))
        refs = mr.get("diff_refs") or {}
        mergeable: bool | None
        if mr.get("detailed_merge_status") is not None:
            status = mr["detailed_merge_status"]
            mergeable = (
                True
                if status == "mergeable"
                else None
                if status in {"checking", "unchecked", "preparing"}
                else False
            )
        else:
            mergeable = {"can_be_merged": True, "checking": None, "unchecked": None}.get(
                str(mr.get("merge_status")), False
            )
        title = str(mr.get("title") or "")
        draft = bool(mr.get("draft")) or title.startswith(DRAFT)
        return {
            "number": int(mr["iid"]),
            "html_url": mr.get("web_url", ""),
            "state": "open" if state == "opened" else "closed",
            "merged": state == "merged",
            "draft": draft,
            "mergeable": mergeable,
            "title": title.removeprefix(DRAFT) if draft else title,
            "body": mr.get("description") or "",
            "user": _login(mr.get("author")),
            "head": {"ref": mr.get("source_branch"), "sha": mr.get("sha") or refs.get("head_sha")},
            "base": {"ref": mr.get("target_branch"), "sha": refs.get("base_sha") or ""},
        }

    # Git refs, repository

    async def branch_head(self, branch: str) -> str | None:
        response = await self._request(
            "GET", f"/repository/branches/{quote(branch, safe='')}", missing_ok=True
        )
        if response.status_code == 404:
            return None
        return str(response.json()["commit"]["id"])

    async def metadata(self) -> dict[str, Any]:
        response = await self._client.request("GET", self._base)
        if 400 <= response.status_code < 500:
            raise HostRefused(response.status_code, _reason(response))
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def branch_rules(self, branch: str) -> list[dict[str, Any]]:
        return []

    # Merge requests

    async def create_pull(
        self, head: str, base: str, title: str, body: str, draft: bool
    ) -> dict[str, Any]:
        response = await self._request(
            "POST",
            "/merge_requests",
            json={
                "source_branch": head,
                "target_branch": base,
                "title": (DRAFT if draft else "") + title,
                "description": body,
            },
        )
        return self._pull(response.json())

    async def find_pull(self, head: str) -> dict[str, Any] | None:
        response = await self._request(
            "GET", "/merge_requests", params={"source_branch": head, "state": "all"}
        )
        found = response.json()
        return self._pull(found[0]) if found else None

    async def open_pulls(self, limit: int) -> list[dict[str, Any]]:
        response = await self._request(
            "GET",
            "/merge_requests",
            params={
                "state": "opened",
                "order_by": "created_at",
                "sort": "desc",
                "per_page": min(limit, PAGE),
            },
        )
        return [self._pull(mr) for mr in response.json()][:limit]

    async def pull(self, number: int) -> dict[str, Any]:
        response = await self._request("GET", f"/merge_requests/{number}")
        return self._pull(response.json())

    async def close_pull(self, number: int) -> dict[str, Any]:
        response = await self._request(
            "PUT", f"/merge_requests/{number}", json={"state_event": "close"}
        )
        return self._pull(response.json())

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        files = []
        for f in await self._list(f"/merge_requests/{number}/diffs"):
            patch = f.get("diff")
            lines = patch.splitlines() if isinstance(patch, str) else []
            status = (
                "added"
                if f.get("new_file")
                else "removed"
                if f.get("deleted_file")
                else "renamed"
                if f.get("renamed_file")
                else "modified"
            )
            entry: dict[str, Any] = {
                "filename": f.get("new_path"),
                "status": status,
                "additions": sum(1 for x in lines if x.startswith("+") and not x.startswith("+++")),
                "deletions": sum(1 for x in lines if x.startswith("-") and not x.startswith("---")),
            }
            if patch:
                entry["patch"] = patch
            if f.get("renamed_file"):
                entry["previous_filename"] = f.get("old_path")
            files.append(entry)
        return files

    # Notes and approvals

    async def create_comment(self, number: int, body: str) -> dict[str, Any]:
        response = await self._request(
            "POST", f"/merge_requests/{number}/notes", json={"body": body}
        )
        result: dict[str, Any] = response.json()
        return result

    async def _human_notes(self, number: int) -> list[dict[str, Any]]:
        notes = await self._list(f"/merge_requests/{number}/notes", sort="asc")
        return [n for n in notes if not n.get("system")]

    async def comments(self, number: int) -> list[dict[str, Any]]:
        return await self._human_notes(number)

    async def create_review(
        self, number: int, event: str, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        """APPROVE is an approval pinned to `commit_id`; the other events are notes, as
        GitLab has no review object (a request for changes is marked in the text)."""
        if event == "APPROVE":
            payload = {} if commit_id is None else {"sha": commit_id}
            await self._request("POST", f"/merge_requests/{number}/approve", json=payload)
            marker = f"{APPROVED_AT}{commit_id}" if commit_id else ""
            text = "\n\n".join(t for t in (marker, body) if t)
            if text:
                await self.create_comment(number, text)
            return {"state": "APPROVED", "commit_id": commit_id}
        text = (REQUEST_CHANGES if event == "REQUEST_CHANGES" else "") + body
        await self.create_comment(number, text)
        return {"state": event, "commit_id": commit_id}

    async def reviews(self, number: int) -> list[dict[str, Any]]:
        """Requests for changes (notes marked as such), then current approvals, each
        pinned to the head the host holds now; so a later approval by the same account
        supersedes its earlier request."""
        reviews: list[dict[str, Any]] = [
            {
                "state": "CHANGES_REQUESTED",
                "user": _login(n.get("author")),
                "body": str(n["body"]).removeprefix(REQUEST_CHANGES),
                "commit_id": None,
            }
            for n in await self._human_notes(number)
            if str(n.get("body", "")).startswith(REQUEST_CHANGES)
        ]
        # GitLab's approvals list carries no commit. The approval is pinned by the
        # marker note this client posts with it; an approval without one has commit_id
        # None and so never counts as an approval of the current head.
        pinned: dict[str, str] = {}
        for n in await self._human_notes(number):
            text = str(n.get("body", ""))
            if text.startswith(APPROVED_AT):
                pinned[_login(n.get("author"))["login"]] = text[len(APPROVED_AT) :].split()[0]
        response = await self._request("GET", f"/merge_requests/{number}/approvals")
        for approval in response.json().get("approved_by", []):
            reviews.append(
                {
                    "state": "APPROVED",
                    "user": _login(approval.get("user")),
                    "body": "",
                    "commit_id": pinned.get(_login(approval.get("user"))["login"]),
                }
            )
        return reviews

    # Checks and merging

    async def check_runs(self, sha: str) -> list[dict[str, Any]]:
        runs = []
        for s in await self._list(f"/repository/commits/{quote(sha)}/statuses"):
            status, conclusion = _STATUS.get(str(s.get("status")), ("queued", None))
            run: dict[str, Any] = {
                "id": s.get("id"),
                "name": s.get("name", ""),
                "status": status,
                "conclusion": conclusion,
                "html_url": s.get("target_url") or "",
            }
            if conclusion == "failure" and s.get("description"):
                self._notes[int(s["id"])] = [
                    {
                        "annotation_level": "failure",
                        "title": str(s.get("name", "")),
                        "message": str(s["description"]),
                    }
                ]
                run["output"] = {"annotations_count": 1}
            runs.append(run)
        return runs

    async def annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return self._notes.get(int(check_run_id), [])

    async def compare(self, base: str, head: str) -> dict[str, Any]:
        """`behind_by` counts the commits of `base` that `head` lacks."""
        response = await self._request(
            "GET", "/repository/compare", params={"from": head, "to": base}
        )
        behind = len(response.json().get("commits") or [])
        sha = await self.branch_head(base)
        return {"behind_by": behind, "base_commit": {"sha": sha or ""}}

    async def merge(self, number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        """Squash-merge only if the head is still `sha` (the host answers 409 if not)."""
        response = await self._request(
            "PUT",
            f"/merge_requests/{number}/merge",
            json={
                "squash": True,
                "sha": sha,
                "squash_commit_message": f"{title}\n\n{message}".strip(),
                "should_remove_source_branch": False,
            },
        )
        done = response.json()
        return {"sha": done.get("merge_commit_sha") or done.get("squash_commit_sha") or ""}

    async def delete_branch(self, branch: str) -> bool:
        response = await self._request(
            "DELETE", f"/repository/branches/{quote(branch, safe='')}", missing_ok=True
        )
        return response.status_code != 404
