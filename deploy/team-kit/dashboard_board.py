"""The board page's data (board 5): one team's board as the owner sees it.

`FixtureBoard` answers from a recorded board (`fixture.board`) and keeps what is posted in
memory only; `kernel_board` asks the team's kernel as its supervisor, through
`GET /v0.2/groups/{name}/board...` and the owner's post, reply, pin and read calls. Both
return the kernel's own shapes, and a team without a board answers `board_disabled` (404).
Nothing here decides who may write: the kernel refuses anyone but the group's supervisor.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

VIEWS = ("overview", "posts", "thread", "search")
ACTIONS = ("post", "reply", "pin", "read")
CHANNEL = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
OWNER = "owner"
PAGE = 30
MAX_TEXT = 65536
MAX_TITLE = 200

Read = Callable[[dict[str, Any]], dict[str, Any]]
Write = Callable[[dict[str, Any]], dict[str, Any]]


def fail(base: Any, code: str, status: int = 400) -> Exception:
    error: Exception = base.DashboardError(code, status)
    return error


class FixtureBoard:
    def __init__(self, base: Any, view: dict[str, Any], recorded: dict[str, Any] | None) -> None:
        self.base, self.recorded = base, recorded
        self.read_to = int(recorded["read"]) if recorded else 0
        self.posts: list[dict[str, Any]] = [dict(p) for p in (recorded or {}).get("posts", [])]
        self.keys: dict[str, dict[str, Any]] = {}
        self.envelope = {k: view[k] for k in ("schema_version", "group", "namespace", "as_of")}

    def enabled(self) -> bool:
        return self.recorded is not None

    def _need(self) -> dict[str, Any]:
        if self.recorded is None:
            raise fail(self.base, "board_disabled", 404)
        return self.recorded

    def _shown(self, post: dict[str, Any]) -> dict[str, Any]:
        replies = sum(1 for p in self.posts if p["parent_id"] == post["post_id"])
        new = post["post_id"] > self.read_to and post["author"] != OWNER
        return {**post, "new": new, "replies": replies}

    def read(self, query: dict[str, Any]) -> dict[str, Any]:
        recorded = self._need()
        live = [p for p in self.posts if not p["archived"]]
        view = query["view"]
        if view == "overview":
            channels = [
                {
                    "name": c,
                    "new": sum(
                        1
                        for p in live
                        if p["channel"] == c
                        and p["post_id"] > self.read_to
                        and p["author"] != OWNER
                    ),
                }
                for c in recorded["channels"]
            ]
            return {
                **self.envelope,
                "channels": channels,
                "new": sum(c["new"] for c in channels),
                "max_post_bytes": recorded["max_post_bytes"],
            }
        if view == "posts":
            channel = query["channel"]
            if channel not in recorded["channels"]:
                raise fail(self.base, "channel_not_found", 404)
            top = [p for p in live if p["channel"] == channel and p["parent_id"] is None]
            top = [p for p in reversed(top) if p["post_id"] < query.get("before", 2**62)]
            shown = [self._shown(p) for p in top[:PAGE]]
            more = shown[-1]["post_id"] if len(top) > PAGE else None
            return {**self.envelope, "channel": channel, "posts": shown, "next": more}
        if view == "thread":
            root = next((p for p in self.posts if p["post_id"] == query["post_id"]), None)
            if root is None:
                raise fail(self.base, "post_not_found", 404)
            replies = [self._shown(p) for p in self.posts if p["parent_id"] == root["post_id"]]
            return {**self.envelope, "post": self._shown(root), "replies": replies}
        words = [w.casefold() for w in re.findall(r"[^\W_]+", query["query"])]
        if not words:
            raise fail(self.base, "invalid_query")
        found = [
            self._shown(p)
            for p in reversed(self.posts)
            if all(w in f"{p['title'] or ''} {p['body']}".casefold() for w in words)
        ]
        return {**self.envelope, "posts": found[:PAGE]}

    def write(self, body: dict[str, Any]) -> dict[str, Any]:
        recorded = self._need()
        action = body["action"]
        if action == "read":
            self.read_to = max([0, *(p["post_id"] for p in self.posts)])
            return {**self.envelope, "last_read_post_id": self.read_to}
        if action == "pin":
            post = next((p for p in self.posts if p["post_id"] == body["post_id"]), None)
            if post is None:
                raise fail(self.base, "post_not_found", 404)
            post["pinned_by"] = OWNER if body["pinned"] else None
            post["pinned_at"] = self.envelope["as_of"] if body["pinned"] else None
            return {**self.envelope, "post": self._shown(post)}
        if body["client_key"] in self.keys:
            return self.keys[body["client_key"]]
        channel, parent = body.get("channel"), None
        if action == "reply":
            root = next((p for p in self.posts if p["post_id"] == body["post_id"]), None)
            if root is None or root["parent_id"] is not None:
                raise fail(self.base, "post_not_found", 404)
            channel, parent = root["channel"], root["post_id"]
        if channel not in recorded["channels"]:
            raise fail(self.base, "channel_not_found", 404)
        if len(body["body"].encode()) > recorded["max_post_bytes"]:
            raise fail(self.base, "post_too_large", 422)
        if not body["body"].strip():
            raise fail(self.base, "invalid_post", 422)
        post = {
            "post_id": max([0, *(p["post_id"] for p in self.posts)]) + 1,
            "channel": channel,
            "author": OWNER,
            "title": body.get("title"),
            "body": body["body"],
            "body_truncated": False,
            "parent_id": parent,
            "mentions": [],
            "created_at": self.envelope["as_of"],
            "pinned_by": None,
            "pinned_at": None,
            "archived": False,
        }
        self.posts.append(post)
        done = {
            **self.envelope,
            "post": self._shown(post),
            "receipt_id": f"owner-{post['post_id']:032x}",
        }
        self.keys[body["client_key"]] = done
        return done


def kernel_board(load: Callable[[str], Any], host_file: Path) -> tuple[Read, Write]:
    """One team's board, read and written as its supervisor through its own host file."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def ask(method: str, path: str, **options: Any) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            params = {"namespace": namespace} | options.pop("params", {})
            found: dict[str, Any] = kernel.request(
                method, f"/groups/{group}/board{path}", params=params, **options
            )
            return found
        finally:
            kernel.close()

    def read(query: dict[str, Any]) -> dict[str, Any]:
        view = query["view"]
        if view == "overview":
            return ask("GET", "")
        if view == "posts":
            params = {"channel": query["channel"]}
            if "before" in query:
                params["before"] = query["before"]
            return ask("GET", "/posts", params=params)
        if view == "thread":
            return ask("GET", f"/posts/{query['post_id']}")
        return ask("GET", "/search", params={"query": query["query"]})

    def write(body: dict[str, Any]) -> dict[str, Any]:
        action = body["action"]
        if action == "read":
            return ask("POST", "/read")
        if action == "pin":
            return ask("POST", f"/posts/{body['post_id']}/pin", json={"pinned": body["pinned"]})
        if action == "reply":
            payload = {"body": body["body"], "client_key": body["client_key"]}
            return ask("POST", f"/posts/{body['post_id']}/replies", json=payload)
        keys = ("channel", "title", "body", "client_key")
        return ask("POST", "/posts", json={k: body[k] for k in keys})

    return read, write
