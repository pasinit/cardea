"""A read-only team dashboard with a supervisor message box (ADR-034, ADR-039 follows).

    python3 -I deploy/team-kit/dashboard.py --fixture deploy/team-kit/dashboard.fixture.json
    python3 -I deploy/team-kit/teamkit.py dashboard --host HOST.json [--port 8765]

One page (`dashboard.html`, `dashboard.js`; plain browser JavaScript, no build step) shows the
group overview, `GET /v0.2/groups/{name}/overview`, as the supervisor sees it. The only write
is the message box: it sends one text message to a role's pool address, `<group>.<role>`.

This server holds no authority of its own. It calls the kernel with the supervisor's own
credential (the same one `teamkit.py` uses), so the kernel's rules decide what is read and
whether the supervisor may mail the role (`mail:<group>.<role>`). It listens on the loopback
interface only, and refuses a request whose Host or Origin is not that address.

A message carries the page's client key. The kernel returns the message already sent for a
repeated key, so a double submit, a retry or a second tab with the same form delivers once.
"""

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
import time
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_MESSAGE_CHARS = 4000
MAX_BODY_BYTES = 16384
MAX_REPLIES = 20
MAIL_PAGE = 50
MAX_MAIL_PAGES = 20
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
TEAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ITEM = re.compile(r"^[a-z][a-z0-9_-]{0,63}/[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CURSOR = re.compile(r"^[0-9a-f-]{36}$")
# Plain words for the codes a pause can leave behind; the page never shows a raw code.
PLAIN_REASONS = {"principal_disabled": "The team has been paused by the owner."}
MAX_REASON = 200
MAIL_FILTERS = {"team", "member", "item", "after", "limit"}
MAIL_LIMIT = 20
DETAIL_FILTERS = {"team", "member", "task", "after", "limit"}
RUNS_PAGE = 20
STATIC = {
    "/": ("dashboard.html", "text/html; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
MEMBER_STATIC = {
    "/member": ("dashboard_member.html", "text/html; charset=utf-8"),
    "/dashboard_member.js": ("dashboard_member.js", "text/javascript; charset=utf-8"),
}
# The page loads its script and the shared stylesheet from this server and talks only to it.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


ROLES = ("owner", "viewer")
COOKIE = "cardea_session"
VIEWER_REASON = "Viewers can watch the team but not change anything; ask an owner."
SESSION_SECONDS = 8 * 3600
OIDC_COOKIE = "cardea_oidc"
OIDC_PATHS = ("/api/oidc/start", "/api/oidc/callback")
ATTRIBUTED = ("text", "comment")  # body fields that carry the acting user's name


class Users:
    """Named human users from a host file: `[{"name", "role": owner|viewer, "token_hash"}]`,
    `token_hash` being the SHA-256 hex of the user's token. Sessions live in memory; the role
    check is plain code, never a model's decision. No token or hash ever leaves this object."""

    def __init__(
        self,
        entries: object,
        ttl: float = SESSION_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(entries, list) or not entries:
            raise DashboardError("invalid_users")
        self.by_hash: dict[str, dict[str, str]] = {}
        self.by_oidc: dict[str, dict[str, str]] = {}
        names: set[str] = set()
        for entry in entries:
            keys = set(entry) if isinstance(entry, dict) else set()
            ok = {"name", "role"} <= keys and keys <= {"name", "role", "token_hash", "oidc"}
            if not ok or not (keys & {"token_hash", "oidc"}):
                raise DashboardError("invalid_users")
            if not all(isinstance(v, str) for v in entry.values()):
                raise DashboardError("invalid_users")
            name, role = entry["name"], entry["role"]
            if not IDENTIFIER.match(name) or role not in ROLES or name in names:
                raise DashboardError("invalid_users")
            user = {"name": name, "role": role}
            if "token_hash" in entry:
                digest = entry["token_hash"].lower()
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest in self.by_hash:
                    raise DashboardError("invalid_users")
                self.by_hash[digest] = user
            if "oidc" in entry:
                subject = entry["oidc"].lower()
                if not subject or subject in self.by_oidc:
                    raise DashboardError("invalid_users")
                self.by_oidc[subject] = user
            names.add(name)
        self.sessions: dict[str, dict[str, str]] = {}
        self.expiry: dict[str, float] = {}
        self.ttl, self.clock = ttl, clock

    @classmethod
    def load(cls, path: Path) -> "Users":
        try:
            return cls(json.loads(path.read_text()))
        except (OSError, ValueError):
            raise DashboardError("invalid_users") from None

    def login(self, token: object) -> tuple[str, dict[str, str]] | None:
        if not isinstance(token, str) or not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for known, user in self.by_hash.items():  # compare against every hash, in constant time
            if hmac.compare_digest(known, digest):
                found = user
        if found is None:
            return None
        return self.open(found), found

    def login_oidc(self, value: str) -> tuple[str, dict[str, str]] | None:
        """A session for the user whose `oidc` entry equals the verified claim, if any."""
        found = self.by_oidc.get(value.lower())
        return (self.open(found), found) if found else None

    def open(self, user: dict[str, str]) -> str:
        now = self.clock()
        for stale in [k for k, t in self.expiry.items() if t <= now]:
            self.sessions.pop(stale, None)
            self.expiry.pop(stale, None)
        session = secrets.token_urlsafe(32)
        self.sessions[session] = user
        self.expiry[session] = now + self.ttl
        return session

    def session_of(self, cookie_header: str | None) -> str | None:
        for part in (cookie_header or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == COOKIE and value:
                return value
        return None

    def user(self, cookie_header: str | None) -> dict[str, str] | None:
        session = self.session_of(cookie_header)
        if session and self.expiry.get(session, 0) <= self.clock():
            self.sessions.pop(session, None)
            self.expiry.pop(session, None)
            return None
        return self.sessions.get(session) if session else None


class DashboardError(Exception):
    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code, self.status = code, status


def plain_reason(value: object) -> str | None:
    """The pause reason as a sentence, or None when it is missing or not text."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    return PLAIN_REASONS.get(text, text[:MAX_REASON])


class Backend(Protocol):
    def overview(self) -> dict[str, Any]: ...

    def status(self) -> dict[str, Any]: ...

    def replies(self) -> list[dict[str, Any]]: ...

    def send(self, role: str, text: str, client_key: str) -> dict[str, Any]: ...

    def mail(self, query: dict[str, Any]) -> dict[str, Any]: ...


def mail_query(raw: str) -> dict[str, Any]:
    """A mail request's filters, checked: `team`, `member`, `item`, `after` and `limit` only."""
    try:
        found = parse_qs(raw, keep_blank_values=True, strict_parsing=bool(raw))
    except ValueError:
        raise DashboardError("invalid_query") from None
    if set(found) - MAIL_FILTERS or any(len(v) != 1 for v in found.values()):
        raise DashboardError("invalid_query")
    query: dict[str, Any] = {k: v[0] for k, v in found.items() if v[0]}
    for key, pattern in (("team", TEAM), ("member", IDENTIFIER), ("item", ITEM), ("after", CURSOR)):
        if key in query and not pattern.match(query[key]):
            raise DashboardError("invalid_query")
    limit = query.get("limit", str(MAIL_LIMIT))
    if not (limit.isascii() and limit.isdigit() and 1 <= int(limit) <= 50):
        raise DashboardError("invalid_query")
    query["limit"] = int(limit)
    return query


BOARD_NAV = b"<!--board-nav-->"
BOARD_FILTERS = {"team", "view", "channel", "post_id", "before", "query"}


def board_query(raw: str) -> dict[str, Any]:
    """A board read's filters, checked. Without `team`, the teams that have a board."""
    try:
        found = parse_qs(raw, keep_blank_values=True, strict_parsing=bool(raw))
    except ValueError:
        raise DashboardError("invalid_query") from None
    if set(found) - BOARD_FILTERS or any(len(v) != 1 for v in found.values()):
        raise DashboardError("invalid_query")
    query: dict[str, Any] = {k: v[0] for k, v in found.items() if v[0]}
    if "team" in query and not TEAM.match(query["team"]):
        raise DashboardError("invalid_query")
    if "team" in query:
        query.setdefault("view", "overview")
        if query["view"] not in ("overview", "posts", "thread", "search"):
            raise DashboardError("invalid_query")
        for key in ("post_id", "before"):
            if key in query:
                value = query[key]
                if not (value.isascii() and value.isdigit() and 1 <= int(value) < 2**62):
                    raise DashboardError("invalid_query")
                query[key] = int(value)
        need = {"posts": "channel", "thread": "post_id", "search": "query"}.get(query["view"])
        if need and need not in query:
            raise DashboardError("invalid_query")
        if len(query.get("query", "")) > 200 or not re.fullmatch(
            r"[a-z][a-z0-9-]{0,31}", query.get("channel", "general")
        ):
            raise DashboardError("invalid_query")
    return query


def detail_query(raw: str) -> dict[str, Any]:
    """A member-page request's filters, checked: `team`, `member`, `task`, `after`, `limit`."""
    try:
        found = parse_qs(raw, keep_blank_values=True, strict_parsing=bool(raw))
    except ValueError:
        raise DashboardError("invalid_query") from None
    if set(found) - DETAIL_FILTERS or any(len(v) != 1 for v in found.values()):
        raise DashboardError("invalid_query")
    query: dict[str, Any] = {k: v[0] for k, v in found.items() if v[0]}
    for key, pattern in (("team", TEAM), ("member", IDENTIFIER), ("task", IDENTIFIER)):
        if key in query and not pattern.match(query[key]):
            raise DashboardError("invalid_query")
    if "after" in query and not IDENTIFIER.match(query["after"]):
        raise DashboardError("invalid_query")
    limit = query.get("limit", str(RUNS_PAGE))
    if not (limit.isascii() and limit.isdigit() and 1 <= int(limit) <= 50):
        raise DashboardError("invalid_query")
    query["limit"] = int(limit)
    return query


def team_state(view: dict[str, Any]) -> str:
    """`paused`, `running`, `stalled` or `idle`, from one overview.

    Paused: the group is not active, or every member is disabled. Running: a member has a run
    in progress. Stalled: nothing runs, yet mail waits, mail was dead-lettered or a claim is
    held. Otherwise idle.
    """
    members_ = [m for pool in view.get("pools", []) for m in pool["members"]]
    if view.get("state") != "active" or (members_ and all(m["disabled"] for m in members_)):
        return "paused"
    if any(m["active_task_id"] for m in members_):
        return "running"
    mail = view.get("mailbox", {}).get("addresses", [])
    if any(a["pending"] or a["dead"] for a in mail) or any(m["claims"] for m in members_):
        return "stalled"
    return "idle"


def roles(view: dict[str, Any]) -> list[str]:
    return [str(pool["name"]) for pool in view.get("pools", [])]


def members_of(view: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for pool in view.get("pools", []) for m in pool["members"]]


def members(view: dict[str, Any]) -> set[str]:
    return {str(m["principal_id"]) for pool in view.get("pools", []) for m in pool["members"]}


# A recorded fixture's own data beside the overview: what the other routes would return (see
# dashboard_fixtures.py). It is never part of the overview served to the page.
EXTRAS = "fixture"
# A full ISO 8601 time, as the kernel writes one; only those are moved by `rebase`.
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


def rebase(document: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A recorded fixture moved in time so that its `as_of` is `now`: every timestamp in it
    shifts by the same amount, so the page's ages ("3 h ago") read as they were recorded."""
    try:
        shift = now - datetime.fromisoformat(document["as_of"])
    except (KeyError, TypeError, ValueError):
        return document

    def move(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: move(v) for k, v in value.items()}
        if isinstance(value, list):
            return [move(v) for v in value]
        if isinstance(value, str) and STAMP.match(value):
            return (datetime.fromisoformat(value) + shift).isoformat(timespec="seconds")
        return value

    moved: dict[str, Any] = move(document)
    return moved


def page_of(items: list[dict[str, Any]], key: str, query: dict[str, Any]) -> dict[str, Any]:
    """One page of recorded items (newest first), continued after the item whose `key` is
    `after`: the kernel's paging, for a fixture."""
    start = 0
    if query.get("after"):
        found = next((i for i, item in enumerate(items) if item[key] == query["after"]), None)
        if found is None:
            raise DashboardError("invalid_cursor")
        start = found + 1
    limit = int(query.get("limit", MAIL_LIMIT))
    chunk = items[start : start + limit]
    more = start + limit < len(items)
    return {"total": len(items), "items": chunk, "next": chunk[-1][key] if more else None}


class FixtureBackend:
    """Serves a recorded overview; a message is recorded here and goes nowhere.

    A fixture may carry, under `fixture`, what the other routes would return (the pause
    record, the mail view, member pages, run calls and replies): those are served from it,
    and made-up defaults otherwise."""

    def __init__(self, view: dict[str, Any], replies: list[dict[str, Any]] | None = None) -> None:
        extras = view.get(EXTRAS)
        self.extras: dict[str, Any] = extras if isinstance(extras, dict) else {}
        self.view = {k: v for k, v in view.items() if k != EXTRAS}
        self.recorded = replies or list(self.extras.get("replies", []))
        self.sent: dict[str, dict[str, Any]] = {}
        self.decided: set[str] = set()
        self.dead_done: dict[int, str] = {}

    def overview(self) -> dict[str, Any]:
        return self.view

    def paused(self) -> bool:
        """Whether the fixture is a team whose supervisor was disabled: it records a pause."""
        return isinstance(self.extras.get("pause"), dict)

    def guard(self) -> None:
        """A read that needs an enabled supervisor (the group itself): the kernel refuses it
        for a paused team, though it serves that team's overview."""
        if self.paused():
            raise DashboardError("principal_disabled", 403)

    def pause_record(self) -> dict[str, Any]:
        """The host's pause record as the fixture recorded it: `{paused_at, reason}`."""
        pause = self.extras.get("pause")
        if isinstance(pause, dict):
            return {"paused_at": pause.get("paused_at"), "reason": pause.get("reason")}
        return {"paused_at": self.view.get("paused_at"), "reason": self.view.get("pause_reason")}

    def status(self) -> dict[str, Any]:
        if team_state(self.view) == "paused":
            record = self.pause_record()
            reason = plain_reason(record["reason"])
            since = record["paused_at"]
            return {
                "paused": True,
                "pause": {"since": since if isinstance(since, str) else None, "reason": reason},
                "view": self.view,
            }
        return self.view

    def replies(self) -> list[dict[str, Any]]:
        return self.recorded[:MAX_REPLIES]

    def needs(self) -> dict[str, Any]:
        """What waits on the owner, as the fixture recorded it (`fixture.needs`), less the
        items decided since."""
        recorded = self.extras.get("needs")
        items = recorded if isinstance(recorded, list) else []
        left = [i for i in items if i["record_id"] not in self.decided]
        envelope = {k: self.view[k] for k in ("schema_version", "group", "namespace", "as_of")}
        mail = self.extras.get("needs_mail")
        mail = mail if isinstance(mail, dict) else {}
        dead = [d for d in mail.get("dead_mail", []) if d["delivery_id"] not in self.dead_done]
        questions = list(mail.get("questions", []))
        return {
            **envelope,
            "items": left,
            "questions": questions,
            "updates": list(mail.get("updates", [])),
            "dead_mail": dead,
            "waiting_count": len(left) + len(questions),
            "truncated": 0,
        }

    def dead_mail_action(self, delivery_id: int, action: str) -> dict[str, Any]:
        """Recorded here only: the fixture's undeliverable message leaves the list."""
        if self.paused():  # the kernel serves the list to a disabled supervisor, not this
            raise DashboardError("principal_disabled", 403)
        mail = self.extras.get("needs_mail")
        known = mail.get("dead_mail", []) if isinstance(mail, dict) else []
        if not any(d["delivery_id"] == delivery_id for d in known):
            raise DashboardError("dead_mail_not_found", 404)
        if delivery_id in self.dead_done:
            raise DashboardError("dead_mail_settled", 409)
        self.dead_done[delivery_id] = action
        receipt = f"fixture-{delivery_id}"
        return {"delivery_id": delivery_id, "action": action, "receipt_id": receipt}

    def decide(self, record_id: str, decision: str, comment: str) -> dict[str, Any]:
        """Recorded here only: the fixture's item leaves the list."""
        if self.paused():
            raise DashboardError("principal_disabled", 403)
        found = next((i for i in self.needs()["items"] if i["record_id"] == record_id), None)
        if found is None:
            raise DashboardError("not_waiting_on_owner", 409)
        self.decided.add(record_id)
        title = (
            f"Mock approved: {record_id} v{found['mock_version']}"
            if decision == "approve"
            else f"Recorded: {decision} {record_id}"
        )
        return {"record_id": record_id, "decision": decision, "recorded_as": title}

    def send(self, role: str, text: str, client_key: str) -> dict[str, Any]:
        group = self.view["group"]
        message = {"role": role, "text": text}
        if self.sent.setdefault(client_key, message) != message:
            raise DashboardError("request_conflict", 409)
        return {"message_id": f"fixture-{len(self.sent)}", "to": {"pool": f"{group}.{role}"}}

    def mail(self, query: dict[str, Any]) -> dict[str, Any]:
        """The recorded mail view, filtered by member (sent by it, to it or to its pool) and
        by item, one page at a time; without recorded mail, none."""
        recorded = self.extras.get("mail")
        if not isinstance(recorded, list):
            return {"total": 0, "items": [], "next": None}
        member, item = query.get("member"), query.get("item")
        group = self.view["group"]
        pools = {m["principal_id"]: f"{group}.{m['pool']}" for m in members_of(self.view)}

        def wanted(m: dict[str, Any]) -> bool:
            ends = {m["from"]["address"], m["to"]["address"]}
            about = m.get("item") or {}
            mine = member in ends or pools.get(member) == m["to"]["address"]
            named = f"{about.get('collection')}/{about.get('record_id')}" == item
            return (not member or mine) and (not item or named)

        envelope = {k: self.view[k] for k in ("schema_version", "group", "namespace", "as_of")}
        return {**envelope, **page_of([m for m in recorded if wanted(m)], "message_id", query)}

    def detail(self, kind: str, query: dict[str, Any]) -> dict[str, Any]:
        """A member page from the recorded overview with the fixture's recorded grants,
        memory, runs and calls, or made-up ones when it has none."""
        calls, members = self.extras.get("calls", {}), self.extras.get("members", {})
        if kind == "calls" and query.get("task") in calls:
            return page_of(calls[query["task"]], "operation_id", query)
        name = query.get("member", "")
        if kind == "member" and name in members:
            found = next((m for m in members_of(self.view) if m["principal_id"] == name), None)
            if found is None:
                raise DashboardError("member_not_found", 404)
            recorded = members[name]
            runs = recorded["runs"]
            return {
                "member": name,
                "pool": found["pool"],
                "state": found["state"],
                "disabled": found["disabled"],
                "active_task_id": found["active_task_id"],
                "claims": found["claims"],
                "permissions": recorded["permissions"],
                "permissions_truncated": recorded["permissions_truncated"],
                "memory": recorded["memory"],
                "runs": runs[:RUNS_PAGE],
                "runs_next": runs[RUNS_PAGE - 1]["task_id"] if len(runs) > RUNS_PAGE else None,
            }
        if kind == "calls":
            calls = [
                {
                    "operation_id": f"fixture-call-{i}",
                    "tool": "records.transition" if i else "vcs.merge",
                    "state": "succeeded" if i else "failed",
                    "failure_code": None if i else "merge_behind_base",
                    "failure_message": None if i else "the head is behind main",
                    "arguments": '{"transition": "submit"}',
                    "result": "ok",
                    "created_at": f"2026-11-21T08:3{i}:00+00:00",
                    "updated_at": f"2026-11-21T08:3{i}:02+00:00",
                }
                for i in range(3)
            ]
            return {"total": len(calls), "items": calls, "next": None}
        name = query.get("member", "")
        found = next((m for m in members_of(self.view) if m["principal_id"] == name), None)
        if found is None:
            raise DashboardError("member_not_found", 404)
        run = {
            "task_id": "7f0c1d52-3a39-4d0e-9a53-0d3f6f1d1a03",
            "created_at": "2026-11-21T08:30:00+00:00",
            "updated_at": "2026-11-21T08:40:00+00:00",
            "outcome": "succeeded",
            "failure_code": None,
            "cost_usd": 1.25,
        }
        note = {
            "name": "notes.md",
            "bytes": 120,
            "changed_at": "2026-11-21T08:40:00+00:00",
            "text": "Lessons from earlier runs.",
            "truncated": False,
        }
        return {
            "member": name,
            "pool": found["pool"],
            "state": found["state"],
            "disabled": found["disabled"],
            "active_task_id": found["active_task_id"],
            "claims": found["claims"],
            "permissions": [
                {"operation": "repo:cardea", "allowed": True, "reason": None},
                {"operation": "mail:dev-team.tl", "allowed": True, "reason": None},
                {"operation": "groups.manage", "allowed": False, "reason": "not_granted"},
            ],
            "permissions_truncated": 0,
            "memory": {
                "version": 3,
                "archive_bytes": 2048,
                "limit_bytes": 1048576,
                "files": [note],
            },
            "runs": [run],
            "runs_next": None,
        }


class KernelBackend:
    """The kernel, as the supervisor: `request` is `KernelClient.request`."""

    def __init__(
        self,
        request: Callable[..., Any],
        namespace: str,
        group: str,
        pause: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.request, self.namespace, self.group = request, namespace, group
        self.pause = pause
        self.last_view: dict[str, Any] | None = None

    def overview(self) -> dict[str, Any]:
        view: dict[str, Any] = self.request(
            "GET", f"/groups/{self.group}/overview", params={"namespace": self.namespace}
        )
        return view

    def status(self) -> dict[str, Any]:
        """The overview, or for a paused team (the kernel refuses a disabled supervisor with
        `principal_disabled`) `{paused, pause: {since, reason}, view}`, `view` being the last
        overview read or None. Only the pause record's time and reason are copied out of it."""
        try:
            view = self.overview()
        except Exception as error:
            if getattr(error, "code", None) != "principal_disabled":
                raise
            return self.paused(self.last_view)
        self.last_view = view
        return self.paused(view) if team_state(view) == "paused" else view

    def paused(self, view: dict[str, Any] | None) -> dict[str, Any]:
        """`{paused, pause: {since, reason}, view}`; only the pause record's time and reason
        are copied out of the record."""
        try:
            record = self.pause() if self.pause else {}
        except Exception:
            record = {}
        since = record.get("paused_at")
        reason = plain_reason(record.get("reason")) or PLAIN_REASONS["principal_disabled"]
        return {
            "paused": True,
            "pause": {"since": since if isinstance(since, str) else None, "reason": reason},
            "view": view,
        }

    def replies(self) -> list[dict[str, Any]]:
        """The newest messages a group member sent to an instance, as the supervisor sees them."""
        try:
            group = members(self.overview())
        except Exception as error:
            if getattr(error, "code", None) == "principal_disabled":
                return []
            raise
        found: list[dict[str, Any]] = []
        after = ""
        for _ in range(MAX_MAIL_PAGES):
            page: dict[str, Any] = self.request(
                "GET",
                "/mailbox",
                params={"namespace": self.namespace, "after": after, "limit": MAIL_PAGE},
            )
            found += [
                m for m in page["messages"] if m["sender_id"] in group and "instance" in m["to"]
            ]
            after = page.get("next") or ""
            if not after:
                break
        return found[-MAX_REPLIES:][::-1]

    def mail(self, query: dict[str, Any]) -> dict[str, Any]:
        """One page of the team's mail with full text; the kernel refuses a non-supervisor."""
        params = {k: v for k, v in query.items() if k in MAIL_FILTERS - {"team"}}
        page: dict[str, Any] = self.request(
            "GET",
            f"/groups/{self.group}/status/mail/text",
            params={"namespace": self.namespace, **params},
        )
        return page

    def member_detail(self, member: str) -> dict[str, Any]:
        """One member as the supervisor sees it: card, grants, memory and its recent runs.

        Every part is a read the kernel checks live for the supervisor (`groups.manage`).
        """
        found = next((m for m in members_of(self.overview()) if m["principal_id"] == member), None)
        if found is None:
            raise DashboardError("member_not_found", 404)
        detail: dict[str, Any] = self.request(
            "GET",
            f"/groups/{self.group}/status/members/{member}",
            params={"namespace": self.namespace},
        )
        runs = self.runs(member, "", RUNS_PAGE)
        return {
            "member": member,
            "pool": found["pool"],
            "state": found["state"],
            "disabled": found["disabled"],
            "active_task_id": found["active_task_id"],
            "claims": found["claims"],
            "permissions": detail["permissions"],
            "permissions_truncated": detail["permissions_truncated"],
            "memory": detail["memory"],
            "runs": runs["items"],
            "runs_next": runs["next"],
        }

    def runs(self, member: str, after: str, limit: int) -> dict[str, Any]:
        page: dict[str, Any] = self.request(
            "GET",
            f"/groups/{self.group}/status/runs",
            params={"namespace": self.namespace, "member": member, "after": after, "limit": limit},
        )
        return page

    def calls(self, task_id: str, after: str, limit: int) -> dict[str, Any]:
        """One run's receipted tool calls, newest first (the kernel checks the run)."""
        page: dict[str, Any] = self.request(
            "GET",
            f"/groups/{self.group}/status/calls",
            params={
                "namespace": self.namespace,
                "task_id": task_id,
                "after": after,
                "limit": limit,
            },
        )
        return page

    def needs(self) -> dict[str, Any]:
        """The work items waiting on the owner, from the kernel's own view."""
        view: dict[str, Any] = self.request(
            "GET", f"/groups/{self.group}/needs-owner", params={"namespace": self.namespace}
        )
        return view

    def decide(self, record_id: str, decision: str, comment: str) -> dict[str, Any]:
        """The owner's decision on one item, recorded by the kernel as the supervisor."""
        done: dict[str, Any] = self.request(
            "POST",
            f"/groups/{self.group}/needs-owner/{record_id}/decision",
            params={"namespace": self.namespace},
            json={"decision": decision, "comment": comment},
        )
        return done

    def dead_mail_action(self, delivery_id: int, action: str) -> dict[str, Any]:
        """The owner's retry or discard of one undeliverable message, recorded by the kernel."""
        done: dict[str, Any] = self.request(
            "POST",
            f"/groups/{self.group}/needs-owner/dead-mail/{delivery_id}",
            params={"namespace": self.namespace},
            json={"action": action},
        )
        return done

    def release(self, collection: str, record_id: str, reason: str) -> dict[str, Any]:
        """Take a stuck claim back as the supervisor; the kernel checks the grant live and
        records who released it and why."""
        done: dict[str, Any] = self.request(
            "POST",
            f"/collections/{collection}/records/{record_id}/release",
            params={"namespace": self.namespace},
            json={"reason": reason},
        )
        return done

    def wake(self, member: str, client_key: str) -> dict[str, Any]:
        """Start one run of a member now as the supervisor; the kernel checks the grant live and
        starts nothing twice for one key."""
        done: dict[str, Any] = self.request(
            "POST",
            f"/groups/{self.group}/wake",
            params={"namespace": self.namespace},
            json={"member": member, "client_key": client_key},
        )
        return done

    def send(self, role: str, text: str, client_key: str) -> dict[str, Any]:
        return self.send_to({"pool": f"{self.group}.{role}"}, text, client_key)

    def send_to(self, to: dict[str, str], text: str, client_key: str) -> dict[str, Any]:
        """One text message to an address: a pool, `{"pool": "<group>.<role>"}`, or one member,
        `{"instance": "<principal id>"}`. The kernel checks the supervisor's `mail:` grant."""
        sent: dict[str, Any] = self.request(
            "POST",
            "/mailbox",
            json={
                "namespace": self.namespace,
                "client_key": client_key,
                "to": to,
                "parts": [{"text": text}],
            },
        )
        return sent


def send_message(backend: Backend, body: object) -> dict[str, Any]:
    """Validate one message-box submission and hand it to the backend."""
    if not isinstance(body, dict) or set(body) != {"role", "text", "client_key"}:
        raise DashboardError("invalid_message")
    role, text, key = body["role"], body["text"], body["client_key"]
    if not (isinstance(role, str) and isinstance(text, str) and isinstance(key, str)):
        raise DashboardError("invalid_message")
    if not IDENTIFIER.match(key):
        raise DashboardError("invalid_client_key")
    if not text.strip() or len(text) > MAX_MESSAGE_CHARS:
        raise DashboardError("invalid_text")
    if role not in roles(backend.overview()):
        raise DashboardError("unknown_role", 404)
    return backend.send(role, text, key)


def handler(
    backend: Backend,
    port: int,
    static: dict[str, tuple[str, str]] = STATIC,
    writable: bool = True,
    users: Users | None = None,
    oidc: Any = None,
) -> type[BaseHTTPRequestHandler]:
    hosts = {f"{LOOPBACK}:{port}", f"localhost:{port}"}

    def board_on() -> bool:
        """The board page and its nav entry exist only while a team has a board."""
        enabled = getattr(backend, "board_enabled", None)
        return bool(enabled()) if enabled else False

    class Handler(BaseHTTPRequestHandler):
        server_version = "cardea-dashboard"

        def reply(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if getattr(self, "cookie", None):
                self.send_header("Set-Cookie", str(self.cookie))
            self.end_headers()
            self.wfile.write(body)

        def json(self, status: int, document: object, cookie: str | None = None) -> None:
            self.cookie = cookie
            self.reply(status, json.dumps(document).encode(), "application/json")

        def local(self) -> bool:
            """Refuse a rebound DNS name and a page from another origin."""
            origin = self.headers.get("Origin")
            return self.headers.get("Host") in hosts and (
                origin is None or origin.removeprefix("http://") in hosts
            )

        def guarded(self, action: Callable[[], None]) -> None:
            if not self.local():
                return self.json(HTTPStatus.FORBIDDEN, {"code": "forbidden_origin"})
            self.user: dict[str, str] | None = None
            try:
                open_path = self.path == "/api/login" or urlsplit(self.path).path in OIDC_PATHS
                if users is not None and not open_path:
                    self.user = users.user(self.headers.get("Cookie"))
                    if self.user is None:
                        raise DashboardError("login_required", 401)
                    writes = self.command == "POST" and self.path != "/api/logout"
                    if writes and self.user["role"] != "owner":
                        return self.json(
                            HTTPStatus.FORBIDDEN,
                            {"code": "viewer_read_only", "reason": VIEWER_REASON},
                        )
                action()
            except DashboardError as error:
                self.json(error.status, {"code": error.code})
            except Exception as error:  # the kernel's refusal, or it being unreachable
                status = getattr(error, "status", 502)
                code = str(getattr(error, "code", None) or "kernel_unavailable")
                self.json(status if 400 <= status < 600 else 502, {"code": code})

        def do_GET(self) -> None:
            def get() -> None:
                url = urlsplit(self.path)
                if users is not None and oidc is not None and url.path in OIDC_PATHS:
                    return self.oidc_route(users, url)
                if users is not None and url.path == "/api/whoami":
                    return self.json(HTTPStatus.OK, self.user)
                if url.path == "/api/mail":
                    return self.json(HTTPStatus.OK, backend.mail(mail_query(url.query)))
                if url.path in ("/api/member", "/api/calls") and hasattr(backend, "detail"):
                    found = cast(Any, backend).detail(url.path[5:], detail_query(url.query))
                    return self.json(HTTPStatus.OK, found)
                if url.path == "/api/board" and hasattr(backend, "board"):
                    found = cast(Any, backend).board(board_query(url.query))
                    return self.json(HTTPStatus.OK, found)
                if url.path == "/api/needs" and hasattr(backend, "needs"):
                    return self.json(HTTPStatus.OK, cast(Any, backend).needs())
                if url.path == "/api/team-replies" and hasattr(backend, "team_replies"):
                    found = cast(Any, backend).team_replies(mail_query(url.query))
                    return self.json(HTTPStatus.OK, found)
                if url.path == "/api/settings" and hasattr(backend, "settings_current"):
                    current = cast(Any, backend).settings_current(mail_query(url.query))
                    return self.json(HTTPStatus.OK, current)
                if url.path in static:
                    name, kind = static[url.path]
                    page = (HERE / name).read_bytes()
                    if url.path == "/board" and not board_on():
                        return self.json(HTTPStatus.NOT_FOUND, {"code": "not_found"})
                    if kind.startswith("text/html"):
                        link = b'<a href="/board">Board</a>' if board_on() else b""
                        page = page.replace(BOARD_NAV, link)
                    return self.reply(HTTPStatus.OK, page, kind)
                if self.path == "/api/status":
                    return self.json(HTTPStatus.OK, backend.status())
                if self.path == "/api/replies":
                    return self.json(HTTPStatus.OK, backend.replies())
                self.json(HTTPStatus.NOT_FOUND, {"code": "not_found"})

            self.guarded(get)

        def oidc_route(self, users: Users, url: Any) -> None:
            if url.path == "/api/oidc/start":
                where, state = oidc.start()
                bind = f"{OIDC_COOKIE}={state}; Path=/api/oidc; HttpOnly; SameSite=Lax; Max-Age=600"
                return self.redirect(where, bind)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                jar = (self.headers.get("Cookie") or "").split(";")
                pairs = (part.strip().partition("=") for part in jar)
                bound = next((v for k, _, v in pairs if k == OIDC_COOKIE), None)
                found = users.login_oidc(oidc.verified_claim(query, bound))
            except Exception as error:  # an OidcError: its code names why, no detail leaks
                code = getattr(error, "code", None)
                if not isinstance(code, str) or not code.startswith(("oidc_", "invalid_oidc")):
                    raise
                raise DashboardError(code, getattr(error, "status", 401)) from None
            if found is None:
                raise DashboardError("oidc_unmapped_user", 403)
            attrs = f"{COOKIE}=%s; Path=/; HttpOnly; SameSite=Lax"
            self.redirect("/", attrs % found[0])

        def redirect(self, where: str, cookie: str | None) -> None:
            self.cookie = cookie
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def session_route(self, users: Users) -> None:
            attrs = f"{COOKIE}=%s; Path=/; HttpOnly; SameSite=Strict"
            if self.path == "/api/logout":
                users.sessions.pop(users.session_of(self.headers.get("Cookie")) or "", None)
                return self.json(HTTPStatus.OK, {"ok": True}, attrs % "; Max-Age=0")
            if self.headers.get_content_type() != "application/json":
                raise DashboardError("unsupported_media_type", 415)
            size = int(self.headers.get("Content-Length") or -1)
            if not 0 <= size <= MAX_BODY_BYTES:
                raise DashboardError("invalid_message", 413)
            try:
                body = json.loads(self.rfile.read(size))
            except ValueError:
                raise DashboardError("invalid_message") from None
            found = users.login(body.get("token") if isinstance(body, dict) else None)
            if found is None:
                raise DashboardError("unknown_user", 401)
            self.json(HTTPStatus.OK, found[1], attrs % found[0])

        def do_POST(self) -> None:
            def post() -> None:
                if users is not None and self.path in ("/api/login", "/api/logout"):
                    return self.session_route(users)
                step = self.path.removeprefix("/api/settings/")
                settings = step in ("preview", "apply") and hasattr(backend, "settings_change")
                own = {
                    "/api/control": ("control", HTTPStatus.OK),
                    "/api/release": ("release_claim", HTTPStatus.OK),
                    "/api/wake": ("wake_member", HTTPStatus.OK),
                    "/api/decide": ("decide", HTTPStatus.OK),
                    "/api/dead-mail": ("dead_mail", HTTPStatus.OK),
                    "/api/board": ("board_write", HTTPStatus.OK),
                    "/api/team-message": ("team_message", HTTPStatus.CREATED),
                }.get(self.path)
                if settings or (own and hasattr(backend, own[0])):
                    pass
                elif self.path != "/api/message" or not writable:
                    return self.json(HTTPStatus.NOT_FOUND, {"code": "not_found"})
                # A cross-site form cannot send JSON, and a script cannot do so unpreflighted.
                if self.headers.get_content_type() != "application/json":
                    raise DashboardError("unsupported_media_type", 415)
                size = int(self.headers.get("Content-Length") or -1)
                if not 0 <= size <= MAX_BODY_BYTES:
                    raise DashboardError("invalid_message", 413)
                try:
                    body = json.loads(self.rfile.read(size))
                except ValueError:
                    raise DashboardError("invalid_message") from None
                if self.user and isinstance(body, dict):  # the receipt text names who acted
                    for key in ATTRIBUTED:
                        if isinstance(body.get(key), str):
                            body[key] = f"[{self.user['name']}] {body[key]}"
                if own:
                    return self.json(own[1], getattr(backend, own[0])(body))
                if step in ("preview", "apply"):
                    return self.json(HTTPStatus.OK, cast(Any, backend).settings_change(step, body))
                self.json(HTTPStatus.CREATED, send_message(backend, body))

            self.guarded(post)

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(f"dashboard: {format % args}\n")

    return Handler


def server(
    backend: Backend,
    port: int = DEFAULT_PORT,
    bind: str = LOOPBACK,
    static: dict[str, tuple[str, str]] = STATIC,
    writable: bool = True,
    users: Users | None = None,
    oidc: Any = None,
) -> ThreadingHTTPServer:
    """A server on the loopback interface; `port` 0 picks a free port."""
    if bind != LOOPBACK:
        raise DashboardError("bind_not_loopback")
    httpd = ThreadingHTTPServer((bind, port), BaseHTTPRequestHandler)
    httpd.RequestHandlerClass = handler(backend, httpd.server_port, static, writable, users, oidc)
    return httpd


def serve(backend: Backend, port: int = DEFAULT_PORT, **options: Any) -> None:
    httpd = server(backend, port, **options)
    print(f"dashboard on http://{LOOPBACK}:{httpd.server_port}/", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=Path, required=True, help="a recorded overview")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    serve(FixtureBackend(json.loads(args.fixture.read_text())), args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
