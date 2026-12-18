"""A read-only, multi-team dashboard on the owner's loopback interface (ADR-034 follows).

    python3 -I deploy/team-kit/dashboard_teams.py --teams TEAMS.json [--port 8766]
    python3 -I deploy/team-kit/dashboard_teams.py --fixtures dev=A.json aerarium=B.json

One page (`dashboard_teams.html`, `dashboard_teams.js`) shows each team's health and the selected
team's group overview; `dashboard_derive.py` computes what it shows (health, repeated failures,
the roster and work in plain words) and the page only draws it. Each team is read through its own
host file, the one `teamkit.py` uses: that file names the kernel socket and the supervisor's
credential source, so the credential is read by this process and never reaches the page. The
page and its API carry the overviews and, for a team that cannot be read, a short error code.
The message box (`POST /api/team-message`) and the controls are the only write routes.

Each team has a card showing its health (running, idle, stalled, blocked or paused) and a mail view:
`GET /api/mail?team=NAME[&member=ID][&item=COLLECTION/RECORD][&after=CURSOR][&limit=N]` returns
one page of the team's messages with their full text, newest first. The kernel serves it to the
team's supervisor only (`GET /v0.2/groups/{name}/status/mail/text`), checking that authority live
on every read; a refusal is relayed as its error code. The page renders all text with
`textContent`, never as HTML or as a link.

Settings are edited on a second page, `/settings` (`dashboard_settings.html`,
`dashboard_settings.js`), for a team read through a host file:
`GET /api/settings?team=NAME` returns the team's settings as they are now;
`POST /api/settings/preview` `{team, settings}` returns what the change would alter and a
confirmation token, and changes nothing; `POST /api/settings/apply` `{team, settings, confirm}`
applies exactly what that preview showed (`teamsettings_apply.py`: render, provision, apply,
audit). Cancel is the page dropping the preview; a wrong or stale token is refused (409).
Only the team's supervisor may use any of the three: each first reads the group overview as the
supervisor, so the kernel's live check (`groups.manage`) refuses anyone else, and the apply's
own writes are checked again. This process decides nothing about authority. Secrets are not
settings: the host file's credentials and socket are never read into a response, and a
failure is reported by error code, never by a lower layer's message.

TEAMS.json is `{"teams": [{"name": "dev", "host": "path/to/host.json"}, ...]}`. One team being
unreachable shows an error in its column; the others still render.
"""

import argparse
import contextlib
import importlib.util
import json
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, cast

HERE = Path(__file__).resolve().parent
DEFAULT_PORT = 8766
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONFIRM = re.compile(r"^[0-9a-f]{64}$")
RECORD = re.compile(r"^rec-[0-9a-f]{32}$")
MEMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
COLLECTION = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
STATIC = {
    "/member": ("dashboard_member.html", "text/html; charset=utf-8"),
    "/dashboard_member.js": ("dashboard_member.js", "text/javascript; charset=utf-8"),
    "/": ("dashboard_teams.html", "text/html; charset=utf-8"),
    "/board": ("dashboard_board.html", "text/html; charset=utf-8"),
    "/dashboard_board.js": ("dashboard_board.js", "text/javascript; charset=utf-8"),
    "/needs": ("dashboard_needs.html", "text/html; charset=utf-8"),
    "/dashboard_needs.js": ("dashboard_needs.js", "text/javascript; charset=utf-8"),
    "/settings": ("dashboard_settings.html", "text/html; charset=utf-8"),
    "/dashboard_settings.js": ("dashboard_settings.js", "text/javascript; charset=utf-8"),
    "/team-setup": ("dashboard_setup.html", "text/html; charset=utf-8"),
    "/dashboard_setup.js": ("dashboard_setup.js", "text/javascript; charset=utf-8"),
    "/dashboard_teams.js": ("dashboard_teams.js", "text/javascript; charset=utf-8"),
    "/dashboard_common.js": ("dashboard_common.js", "text/javascript; charset=utf-8"),
    # One stylesheet for every page (site redesign): tokens, navigation and components.
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
}


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


base = load("dashboard")
boardlib = load("dashboard_board")
derive = load("dashboard_derive")
DashboardError = base.DashboardError


plain_reason = base.plain_reason
PLAIN_REASONS = base.PLAIN_REASONS
MAX_REASON = base.MAX_REASON


def error_code(error: Exception) -> str:
    """The kernel's error code only: never the exception text, which could carry anything."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and NAME.match(code) else "unreachable"


DECISIONS = ("approve", "request_changes", "answer")
OWNER_MAIL_PAGES = 3  # pages of the newest mail read to find what a paused team told its owner
MAX_COMMENT = 4000


class TeamsBackend:
    """Reads every team's overview; `sources` maps a team name to a function returning its view.

    `mails` maps a team name to a function returning one page of its mail for a filter query.
    """

    def __init__(
        self,
        sources: dict[str, Callable[[], dict[str, Any]]],
        mails: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        hosts: dict[str, Path] | None = None,
        connect: Callable[[dict[str, Any]], Any] | None = None,
        pauses: dict[str, Callable[[], dict[str, Any]]] | None = None,
        guards: dict[str, Callable[[], Any]] | None = None,
        details: dict[str, Callable[[str, dict[str, Any]], dict[str, Any]]] | None = None,
        preview_controls: bool = False,
        releases: dict[str, Callable[[str, str, str], dict[str, Any]]] | None = None,
        wakers: dict[str, Callable[[str, str], dict[str, Any]]] | None = None,
        messengers: dict[str, Any] | None = None,
        needs: dict[str, Callable[[], dict[str, Any]]] | None = None,
        deciders: dict[str, Callable[[str, str, str], dict[str, Any]]] | None = None,
        dead_mailers: dict[str, Callable[[int, str], dict[str, Any]]] | None = None,
        boards: dict[str, tuple[Any, Any]] | None = None,
        snapshots: dict[str, Path] | None = None,
    ) -> None:
        self.snapshots = snapshots or {}
        self.boards = boards or {}
        self.board_seen: tuple[float, bool] = (0.0, False)
        self.needers, self.deciders = needs or {}, deciders or {}
        self.dead_mailers = dead_mailers or {}
        self.messengers = messengers or {}
        self.sources, self.mails = sources, mails or {}
        self.releases = releases or {}
        self.wakers = wakers or {}
        self.pauses, self.guards = pauses or {}, guards or {}
        self.preview_controls = preview_controls
        self.details = details or {}
        self.hosts, self.connect = hosts or {}, connect
        self.owner_mail: dict[str, tuple[Any, list[dict[str, Any]]]] = {}

    def pause(self, name: str, code: str | None = None) -> dict[str, Any]:
        """Since when and why a team is paused, as text: the host's pause record, best effort.
        The record's path and the host file's credentials are never part of it."""
        try:
            record = self.pauses[name]() if name in self.pauses else {}
        except Exception:
            record = {}
        since = record.get("paused_at")
        reason = plain_reason(record.get("reason")) or plain_reason(code)
        return {"since": since if isinstance(since, str) else None, "reason": reason}

    def supervisor_disabled(self, name: str) -> bool:
        """Whether the team's supervisor is disabled, which is what a paused team is.

        The kernel serves the overview to a disabled supervisor (so the owner can see what a
        pause left behind) and says nothing in it about the pause: members stay enabled and the
        group stays active. Only a read that needs an enabled supervisor tells, the group
        itself (`guards`), which the kernel refuses with `principal_disabled`."""
        guard = self.guards.get(name)
        if guard is None:
            return False
        try:
            guard()
        except Exception as error:
            return error_code(error) == "principal_disabled"
        return False

    def owner_updates(self, name: str, view: dict[str, Any]) -> list[dict[str, Any]]:
        """What the members told the owner, for a team whose owner list cannot be read (a kernel
        that refuses it to a paused team): the newest mail to the owner from the mail view, else
        the overview's unanswered mail. Kept while the journal has not moved."""
        key = view.get("cursor") if view.get("cursor") is not None else view.get("as_of")
        cached = self.owner_mail.get(name)
        if cached and cached[0] == key:
            return cached[1]
        read = self.mails.get(name)
        found: list[dict[str, Any]] = []
        try:
            if read is None:
                raise LookupError(name)
            after = ""
            for _ in range(OWNER_MAIL_PAGES):
                query = {"team": name, "limit": base.MAIL_PAGE} | (
                    {"after": after} if after else {}
                )
                page = read(query)
                found += derive.mail_updates(page["items"])
                after = page.get("next") or ""
                if not after:
                    break
        except Exception:
            found = derive.supervisor_updates(view)
        self.owner_mail[name] = (key, found)
        return found

    def owner_needs(self, name: str) -> dict[str, Any] | None:
        """What waits on the owner, or None when the kernel will not say. The kernel serves a
        paused team's owner list (a read); only the owner's actions on it are refused."""
        try:
            return self.needers[name]() if name in self.needers else None
        except Exception:
            return None

    def one(self, name: str) -> dict[str, Any]:
        try:
            view = self.sources[name]()
            state = base.team_state(view)
            if state != "paused" and self.supervisor_disabled(name):
                state = "paused"
            found: dict[str, Any] = {"name": name, "state": state, "view": view}
            found["paused"] = state == "paused"
            if state == "paused":
                found["pause"] = self.pause(name)
            needs = self.owner_needs(name)
            if needs is None and state == "paused":  # a kernel that refuses a paused owner list
                updates = self.owner_updates(name, view)
                needs = {"updates": updates, "questions": [], "items": [], "dead_mail": []}
            # Derived views are additive: a shape they cannot read never hides the team.
            with contextlib.suppress(KeyError, TypeError, ValueError):
                found |= derive.report(view, state, needs, found.get("pause"))
        except Exception as error:  # an unreachable team must not hide the others
            code = error_code(error)
            if code == "principal_disabled":  # a kernel that still refuses a paused team
                paused = self.pause(name, code)
                found = {"name": name, "state": "paused", "paused": True, "pause": paused}
                found["health"] = derive.health({}, "paused", None, paused)
            else:
                found = {"name": name, "error": code}
        found["controls"] = name in self.hosts or self.preview_controls
        return found

    def overview(self) -> dict[str, Any]:
        with ThreadPoolExecutor(max_workers=max(1, len(self.sources))) as pool:
            return {"teams": list(pool.map(self.one, self.sources))}

    def status(self) -> dict[str, Any]:
        return self.overview()

    def replies(self) -> list[dict[str, Any]]:
        return []

    def send(self, role: str, text: str, client_key: str) -> dict[str, Any]:
        raise DashboardError("read_only", 405)

    def team_replies(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """The newest messages the team's members sent to the supervisor."""
        team = query.get("team")
        if team not in self.sources:
            raise DashboardError("unknown_team", 404)
        messenger = self.messengers.get(team)
        if messenger is None:
            return []
        try:
            found: list[dict[str, Any]] = messenger.replies()
            return found
        except Exception as error:
            if error_code(error) == "principal_disabled":
                return []
            raise

    def team_message(self, body: object) -> dict[str, Any]:
        """Send one message as the team's supervisor: `{team, to, text, client_key}`, `to` being
        `{"pool": ROLE}` or `{"instance": MEMBER}` of that team. Refused while the team is
        paused (the same message box rules as the single-team dashboard: text, key, audit)."""
        keys = {"team", "to", "text", "client_key"}
        if not isinstance(body, dict) or set(body) != keys:
            raise DashboardError("invalid_message")
        name, to, text, key = body["team"], body["to"], body["text"], body["client_key"]
        if not (isinstance(name, str) and isinstance(text, str) and isinstance(key, str)):
            raise DashboardError("invalid_message")
        if not isinstance(to, dict) or len(to) != 1:
            raise DashboardError("invalid_message")
        kind, target = next(iter(to.items()))
        if kind not in ("pool", "instance") or not isinstance(target, str):
            raise DashboardError("invalid_message")
        if not base.IDENTIFIER.match(key):
            raise DashboardError("invalid_client_key")
        if not text.strip() or len(text) > base.MAX_MESSAGE_CHARS:
            raise DashboardError("invalid_text")
        if name not in self.sources:
            raise DashboardError("unknown_team", 404)
        messenger = self.messengers.get(name)
        if messenger is None:
            raise DashboardError("messages_unavailable", 404)
        try:
            view = self.sources[name]()
        except Exception as error:
            if error_code(error) == "principal_disabled":
                raise DashboardError("team_paused", 409) from None
            raise
        if base.team_state(view) == "paused" or self.supervisor_disabled(name):
            raise DashboardError("team_paused", 409)
        if kind == "pool" and target not in base.roles(view):
            raise DashboardError("unknown_role", 404)
        if kind == "instance" and target not in base.members(view):
            raise DashboardError("unknown_member", 404)
        address = {"pool": f"{view['group']}.{target}"} if kind == "pool" else {"instance": target}
        sent: dict[str, Any] = messenger.send_to(address, text, key)
        return sent

    def mail(self, query: dict[str, Any]) -> dict[str, Any]:
        team = query.get("team")
        if team not in self.sources:
            raise DashboardError("unknown_team", 404)
        read = self.mails.get(team)
        return read(query) if read else {"total": 0, "items": [], "next": None}

    def _needs_of(self, name: str) -> dict[str, Any]:
        refused = False  # a kernel that refuses a paused team its owner list
        try:
            found = self.needers[name]()
            entry = {
                "team": name,
                "items": found["items"],
                "questions": found.get("questions", []),
                "updates": found.get("updates", []),
                "dead_mail": found.get("dead_mail", []),
            }
        except Exception as error:  # one unreachable team must not hide the others
            code = error_code(error)
            if code != "principal_disabled":
                return {"team": name, "error": code}
            refused = True
            entry = {"team": name, "items": [], "questions": [], "updates": [], "dead_mail": []}
        try:  # additive: names for addresses, titles for ids, the updates folded, failures
            view = self.sources[name]()
        except Exception:
            view = {}
        paused = (
            refused
            or (bool(view) and base.team_state(view) == "paused")
            or self.supervisor_disabled(name)
        )
        if refused:
            entry["updates"] = self.owner_updates(name, view)  # what a paused team still serves
        try:
            derived: dict[str, Any] = derive.needs_view(view, entry)
        except (KeyError, TypeError, ValueError):
            return entry
        if paused:  # a team the owner paused is not blocked; what blocked it is kept apart
            derived |= {"paused": True, "pause": self.pause(name, "principal_disabled")}
            derived |= {"was_blocked": derived["blockers"], "blockers": []}
        return entry | derived

    def needs(self) -> dict[str, Any]:
        """Every team's work items waiting on the owner, as the kernel's view of each says:
        `{teams: [{team, items | error}], count}`; a paused team's are listed too (`paused`,
        its actions refused by the kernel until it resumes). Added to each team: `questions`,
        `dead_mail` and `updates` with names and clean text, `digest` (the updates, repeats
        folded) and `blockers` (repeated failures); `blocked`, the teams with a blocker; and
        `paused`, the teams whose supervisor is disabled, with what blocked them."""
        with ThreadPoolExecutor(max_workers=max(1, len(self.sources))) as pool:
            teams = list(pool.map(self._needs_of, self.sources))
        waiting = sum(len(t.get("items", [])) + len(t.get("questions", [])) for t in teams)
        blocked = [
            {
                "team": t["team"],
                "blockers": t["blockers"],
                "headline": derive.blocked_headline(t["blockers"]),
            }
            for t in teams
            if t.get("blockers")
        ]
        paused = [
            {
                "team": t["team"],
                "since": t["pause"]["since"],
                "reason": t["pause"]["reason"],
                "was_blocked": derive.blocked_headline(t["was_blocked"])
                if t["was_blocked"]
                else None,
            }
            for t in teams
            if t.get("paused")
        ]
        return {"teams": teams, "count": waiting, "blocked": blocked, "paused": paused}

    def dead_mail(self, body: object) -> dict[str, Any]:
        """The owner's retry or discard of one undeliverable message, `{team, delivery_id,
        action}`; the kernel records it once and refuses anyone but the team's supervisor.
        `delivery_id` is the kernel's integer id, as `needs-owner` lists it."""
        if not isinstance(body, dict) or set(body) != {"team", "delivery_id", "action"}:
            raise DashboardError("invalid_dead_mail")
        team, delivery, action = body["team"], body["delivery_id"], body["action"]
        if not isinstance(team, str) or team not in self.sources:
            raise DashboardError("unknown_team", 404)
        if not (
            type(delivery) is int  # not bool, not a string: the kernel's id, unchanged
            and 0 < delivery < 2**63
            and action in ("retry", "discard")
        ):
            raise DashboardError("invalid_dead_mail")
        act = self.dead_mailers.get(team)
        if act is None:
            raise DashboardError("decision_unavailable", 404)
        return act(delivery, str(action))

    def decide(self, body: object) -> dict[str, Any]:
        """The owner's decision on one item, `{team, record_id, decision, comment}`; the
        kernel records it and refuses anyone but the team's supervisor."""
        wanted = {"team", "record_id", "decision", "comment"}
        if not isinstance(body, dict) or set(body) != wanted:
            raise DashboardError("invalid_decision")
        team, record_id = body["team"], body["record_id"]
        decision, comment = body["decision"], body["comment"]
        if not isinstance(team, str) or team not in self.sources:
            raise DashboardError("unknown_team", 404)
        if not (
            isinstance(record_id, str)
            and RECORD.fullmatch(record_id)
            and decision in DECISIONS
            and isinstance(comment, str)
            and len(comment) <= MAX_COMMENT
        ):
            raise DashboardError("invalid_decision")
        if decision != "approve" and not comment.strip():
            raise DashboardError("comment_required")
        decide = self.deciders.get(team)
        if decide is None:
            raise DashboardError("decision_unavailable", 404)
        return decide(record_id, decision, comment.strip())

    def _board_of(self, team: str) -> dict[str, Any]:
        try:
            found = self.boards[team][0]({"view": "overview"})
            return {"team": team, "enabled": True, "new": found["new"]}
        except Exception as error:
            code = error_code(error)
            if code == "board_disabled":
                return {"team": team, "enabled": False}
            return {"team": team, "enabled": True, "error": code}

    def board_enabled(self) -> bool:
        """Whether any team has a board (looked up at most every 30 seconds)."""
        at, found = self.board_seen
        if time.monotonic() - at > 30:
            with ThreadPoolExecutor(max_workers=max(1, len(self.boards))) as pool:
                found = any(t["enabled"] for t in pool.map(self._board_of, self.boards))
            self.board_seen = (time.monotonic(), found)
        return found

    def board(self, query: dict[str, Any]) -> dict[str, Any]:
        """Without `team`: `{teams: [{team, enabled, new}]}`. With one, the kernel's board
        view of it (`view` overview, posts, thread or search), nothing derived here."""
        if "team" not in query:
            with ThreadPoolExecutor(max_workers=max(1, len(self.boards))) as pool:
                teams = list(pool.map(self._board_of, self.boards))
            return {"teams": teams}
        team = query["team"]
        if team not in self.boards:
            raise DashboardError("unknown_team", 404)
        return cast(dict[str, Any], self.boards[team][0](query))

    def board_write(self, body: object) -> dict[str, Any]:
        """The owner's post, reply, pin or read mark, as `{team, action, ...}`; the kernel
        sets the author and refuses anyone but the team's supervisor."""
        if not isinstance(body, dict) or not isinstance(body.get("team"), str):
            raise DashboardError("invalid_board_request")
        team, action = body["team"], body.get("action")
        if team not in self.boards:
            raise DashboardError("unknown_team", 404)
        shape = {
            "post": {"team", "action", "channel", "title", "body", "client_key"},
            "reply": {"team", "action", "post_id", "body", "client_key"},
            "pin": {"team", "action", "post_id", "pinned"},
            "read": {"team", "action"},
        }.get(str(action))
        if shape is None or set(body) != shape:
            raise DashboardError("invalid_board_request")
        for key, ok in (
            ("channel", lambda v: isinstance(v, str) and boardlib.CHANNEL.match(v)),
            ("title", lambda v: isinstance(v, str) and 0 < len(v.strip()) <= boardlib.MAX_TITLE),
            ("body", lambda v: isinstance(v, str) and 0 < len(v) <= boardlib.MAX_TEXT),
            ("client_key", lambda v: isinstance(v, str) and boardlib.KEY.match(v)),
            ("post_id", lambda v: type(v) is int and 0 < v < 2**62),
            ("pinned", lambda v: type(v) is bool),
        ):
            if key in body and not ok(body[key]):
                raise DashboardError("invalid_board_request")
        self.board_seen = (0.0, False)
        return cast(dict[str, Any], self.boards[team][1](body))

    def release_claim(self, body: object) -> dict[str, Any]:
        """Release one stuck claim as the team's supervisor; the kernel refuses anyone else."""
        wanted = {"team", "collection", "record_id", "reason"}
        if not isinstance(body, dict) or set(body) != wanted:
            raise DashboardError("invalid_release")
        team, collection, record_id, reason = (
            body["team"],
            body["collection"],
            body["record_id"],
            body["reason"],
        )
        if not isinstance(team, str) or team not in self.sources:
            raise DashboardError("unknown_team", 404)
        if not (
            isinstance(collection, str)
            and COLLECTION.fullmatch(collection)
            and isinstance(record_id, str)
            and RECORD.fullmatch(record_id)
            and isinstance(reason, str)
            and 1 <= len(reason.strip()) <= 500
        ):
            raise DashboardError("invalid_release")
        release = self.releases.get(team)
        if release is None:
            raise DashboardError("release_unavailable", 404)
        return release(collection, record_id, reason.strip())

    def wake_member(self, body: object) -> dict[str, Any]:
        """Wake one member of a team as its supervisor: `{team, member, client_key}`. The kernel
        starts at most one run per key and answers with a receipt."""
        if not isinstance(body, dict) or set(body) != {"team", "member", "client_key"}:
            raise DashboardError("invalid_wake")
        team, member, key = body["team"], body["member"], body["client_key"]
        if not isinstance(team, str) or team not in self.sources:
            raise DashboardError("unknown_team", 404)
        if not (
            isinstance(member, str)
            and MEMBER.fullmatch(member)
            and isinstance(key, str)
            and MEMBER.fullmatch(key)
        ):
            raise DashboardError("invalid_wake")
        wake = self.wakers.get(team)
        if wake is None:
            raise DashboardError("wake_unavailable", 404)
        return wake(member, key)

    def control(self, body: object) -> dict[str, Any]:
        """Pause or resume the whole team: `{team, action, confirm: true[, reason]}`.

        Nothing happens without `confirm: true` (the page asks first). Pausing needs the
        kernel to accept the supervisor's live read of the team. A paused team's supervisor is
        disabled: the kernel serves it the overview all the same, but refuses the group itself
        with `principal_disabled`, which is how a pause is told from a running team; any other
        refusal stops the action. The kit's own `pause` and `resume` do the work and
        every attempt is appended to the settings audit file.
        """
        if not isinstance(body, dict) or not {"team", "action", "confirm"} <= set(body):
            raise DashboardError("invalid_control")
        name, action, reason = body["team"], body["action"], body.get("reason")
        if set(body) - {"team", "action", "confirm", "reason"} or body["confirm"] is not True:
            raise DashboardError("invalid_control")
        if action not in ("pause", "resume"):
            raise DashboardError("invalid_control")
        if reason is not None and not isinstance(reason, str):
            raise DashboardError("invalid_control")
        if not isinstance(name, str) or name not in self.sources:
            raise DashboardError("unknown_team", 404)
        if name not in self.hosts:
            raise DashboardError("controls_unavailable", 404)
        try:
            self.sources[name]()  # the kernel decides, live, who may read the team
            readable = True
        except Exception as error:
            if error_code(error) != "principal_disabled":
                raise
            readable = False
        if readable and self.supervisor_disabled(name):
            readable = False  # the overview is served to a disabled supervisor: the group is not
        if action == "pause" and not readable:
            raise DashboardError("already_paused", 409)
        if action == "resume" and readable:
            raise DashboardError("not_paused", 409)
        kit, _, applier = apply_modules()
        host = kit.load_host(self.hosts[name])
        audit = applier.audit_path(kit, host)

        def record(outcome: str) -> None:
            line = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "control": action}
            line |= {"by": "dashboard", "outcome": outcome}
            with audit.open("a") as out:
                out.write(json.dumps(line) + "\n")

        try:
            record("started")  # a change that cannot be recorded is not made
        except OSError:
            raise DashboardError("audit_unavailable", 500) from None
        try:
            if action == "pause":
                kit.pause(host, reason)
            else:
                kit.resume(host)
        except Exception:
            record("failed")
            raise DashboardError("control_failed", 500) from None
        record("done")
        return {"status": "paused" if action == "pause" else "resumed"}

    def detail(self, kind: str, query: dict[str, Any]) -> dict[str, Any]:
        """A member's page (`kind` "member") or one run's tool calls ("calls"), as the team's
        supervisor: the kernel refuses anyone else and a member or run outside the group."""
        team = query.get("team")
        if team not in self.sources:
            raise DashboardError("unknown_team", 404)
        read = self.details.get(team)
        if read is None:
            raise DashboardError("detail_unavailable", 404)
        return read(kind, query)

    def _settings_team(self, name: object, write: bool = False) -> Path:
        """The team's host file, once the kernel has confirmed the caller is its supervisor.

        The overview is readable while the team is paused, so a preview or an apply (`write`)
        also passes the guard: a read the kernel refuses for a disabled supervisor."""
        if not isinstance(name, str) or name not in self.sources:
            raise DashboardError("unknown_team", 404)
        if name not in self.hosts:
            # A paused team is told apart from one without a file: the reason differs.
            paused = self.one(name).get("state") == "paused"
            raise DashboardError("settings_paused" if paused else "settings_unavailable", 404)
        self.sources[name]()  # the group overview: the kernel refuses a non-supervisor, live
        if write and name in self.guards:
            self.guards[name]()  # ... and a disabled one: no change to a paused team
        return self.hosts[name]

    def _last_known(self, name: object) -> dict[str, Any] | None:
        """A paused team's last applied settings, from the sanitized snapshot `apply_settings`
        wrote: read-only, whitelisted again here. None when there is none."""
        if not isinstance(name, str) or name not in self.snapshots:
            return None
        if name in self.hosts and self.hosts[name].exists():
            return None
        if self.one(name).get("state") != "paused":
            return None
        try:
            found = json.loads(self.snapshots[name].read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(found, dict):
            return None
        self.sources[name]()  # the kernel refuses a non-supervisor, live
        applier = load("teamsettings_apply")
        return {"settings": applier.snapshot_of(found), "read_only": True}

    def settings_current(self, query: dict[str, Any]) -> dict[str, Any]:
        last = self._last_known(query.get("team"))
        if last is not None:
            return last
        name = query.get("team")
        if (
            isinstance(name, str)
            and self.preview_controls
            and name in self.snapshots
            and name not in self.hosts
        ):
            # Preview fixtures have no host file: show the recorded settings to see the page.
            applier = load("teamsettings_apply")
            return {"settings": applier.snapshot_of(json.loads(self.snapshots[name].read_text()))}
        path = self._settings_team(name)
        kit, model, _ = apply_modules()
        host = kit.load_host(path)
        return {"settings": model.current(host, kit, paused=bool(kit.read_pause_record(host)))}

    def settings_change(self, step: str, body: object) -> dict[str, Any]:
        """Preview (`step` "preview") or confirm (`step` "apply") one settings change."""
        wanted = {"team", "settings"} | ({"confirm"} if step == "apply" else set())
        if not isinstance(body, dict) or set(body) != wanted:
            raise DashboardError("invalid_change")
        team = body["team"]
        fixture = self.preview_controls and team in self.snapshots and team not in self.hosts
        if fixture and step == "preview":
            return fixture_preview(body["settings"])
        path = self._settings_team(body["team"], write=True)
        confirm = body.get("confirm")
        if step == "apply" and not (isinstance(confirm, str) and CONFIRM.match(confirm)):
            raise DashboardError("invalid_confirm")
        _, model, applier = apply_modules()
        try:
            found = applier.apply_settings(
                path,
                body["settings"],
                confirm=confirm,
                connect=self.connect,
                snapshot=self.snapshots.get(body["team"]),
            )
        except model.SettingsError as error:
            raise DashboardError(f"invalid_settings: {error}", 422) from None
        except applier.ApplyError as error:
            raise DashboardError(f"refused: {error}", 422) from None
        if step == "apply" and found["status"] == "needs_confirmation":
            raise DashboardError("confirmation_mismatch", 409)
        return {
            "status": found["status"],
            "confirm": found["confirm"],
            "changes": found["preview"]["changes"],
            "problems": found["preview"]["problems"],
            "lines": model.render(found["preview"]),
        }


def fixture_preview(settings: object) -> dict[str, Any]:
    """Preview only: a fixture team has no host file, so the review step shows made-up lines."""
    roles = settings.get("roles", {}) if isinstance(settings, dict) else {}
    lines = []
    for name, role in roles.items():
        if isinstance(role, dict):
            lines.append(f"+ [team.roles.{name}] grants = {json.dumps(role.get('grants', []))}")
    return {
        "status": "needs_confirmation",
        "confirm": "0" * 64,
        "changes": [],
        "problems": [],
        "lines": lines or ["(no host-file change)"],
    }


def apply_modules() -> tuple[ModuleType, ModuleType, ModuleType]:
    """The team kit, the settings model and the apply module."""
    applier = load("teamsettings_apply")
    kit, model = applier._modules()
    return kit, model, applier


def read_teams(path: Path) -> list[tuple[str, Path]]:
    document = json.loads(path.read_text())
    entries = document.get("teams") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not entries:
        raise DashboardError("teams file needs a non-empty `teams` list")
    teams: list[tuple[str, Path]] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"name", "host"}:
            raise DashboardError("each team has exactly `name` and `host`")
        name = entry["name"]
        if not isinstance(name, str) or not NAME.match(name):
            raise DashboardError(f"invalid team name {name!r}")
        if name in [n for n, _ in teams]:
            raise DashboardError(f"duplicate team {name!r}")
        teams.append((name, (path.parent / str(entry["host"])).expanduser()))
    return teams


def kernel_source(
    host_file: Path,
) -> tuple[Callable[[], dict[str, Any]], Callable[[dict[str, Any]], dict[str, Any]]]:
    """One team's overview and its mail, read as its supervisor through its own host file."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def read() -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            view: dict[str, Any] = base.KernelBackend(kernel.request, namespace, group).overview()
            return view
        finally:
            kernel.close()

    def read_mail(query: dict[str, Any]) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            backend = base.KernelBackend(kernel.request, namespace, group)
            result: dict[str, Any] = backend.mail(query)
            return result
        finally:
            kernel.close()

    return read, read_mail


class KernelMessenger:
    """Sends as, and reads replies to, one team's supervisor through its host file."""

    def __init__(self, host_file: Path) -> None:
        self.kit = load("teamkit")
        self.host = self.kit.load_host(host_file)
        self.namespace, self.group, _, _ = self.kit._names(self.host)

    def call(self, name: str, *args: Any) -> Any:
        kernel = self.kit.client(self.host)
        try:
            backend = base.KernelBackend(kernel.request, self.namespace, self.group)
            return getattr(backend, name)(*args)
        finally:
            kernel.close()

    def send_to(self, to: dict[str, str], text: str, key: str) -> dict[str, Any]:
        sent: dict[str, Any] = self.call("send_to", to, text, key)
        return sent

    def replies(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.call("replies")
        return found


class FixtureMessenger:
    """Preview only: keeps what is sent in memory; the replies are the fixture's recorded ones."""

    def __init__(self, recorded: list[dict[str, Any]] | None = None) -> None:
        self.sent: dict[str, dict[str, Any]] = {}
        self.recorded = recorded or []

    def send_to(self, to: dict[str, str], text: str, key: str) -> dict[str, Any]:
        return self.sent.setdefault(key, {"message_id": f"preview-{len(self.sent) + 1}", "to": to})

    def replies(self) -> list[dict[str, Any]]:
        return self.recorded[: base.MAX_REPLIES]


def pause_source(host_file: Path) -> Callable[[], dict[str, Any]]:
    kit = load("teamkit")
    host = kit.load_host(host_file)
    return lambda: dict(kit.read_pause_record(host))


def guard_source(host_file: Path) -> Callable[[], Any]:
    """A read the kernel refuses unless the supervisor is enabled (unlike the overview, which a
    paused team's supervisor may still read): the group itself."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def check() -> None:
        kernel = kit.client(host)
        try:
            kernel.request("GET", f"/groups/{group}", params={"namespace": namespace})
        finally:
            kernel.close()

    return check


def kernel_detail(host_file: Path) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """One team's member page and run calls, read as its supervisor through its host file."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def read(kind: str, query: dict[str, Any]) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            backend = base.KernelBackend(kernel.request, namespace, group)
            if kind == "member":
                if "member" not in query:
                    raise DashboardError("invalid_query")
                found: dict[str, Any] = backend.member_detail(query["member"])
                return found
            if "task" not in query:
                raise DashboardError("invalid_query")
            page: dict[str, Any] = backend.calls(
                query["task"], query.get("after", ""), query["limit"]
            )
            return page
        finally:
            kernel.close()

    return read


def kernel_release(host_file: Path) -> Callable[[str, str, str], dict[str, Any]]:
    """One team's claim release, sent as its supervisor through its host file."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def release(collection: str, record_id: str, reason: str) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            backend = base.KernelBackend(kernel.request, namespace, group)
            done: dict[str, Any] = backend.release(collection, record_id, reason)
            return done
        finally:
            kernel.close()

    return release


def kernel_wake(host_file: Path) -> Callable[[str, str], dict[str, Any]]:
    """One team's wake, sent as its supervisor through its host file."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def wake(member: str, client_key: str) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            backend = base.KernelBackend(kernel.request, namespace, group)
            done: dict[str, Any] = backend.wake(member, client_key)
            return done
        finally:
            kernel.close()

    return wake


def kernel_needs(
    host_file: Path,
) -> tuple[
    Callable[[], dict[str, Any]],
    Callable[[str, str, str], dict[str, Any]],
    Callable[[int, str], dict[str, Any]],
]:
    """One team's waiting-on-owner view, and the owner's decision, as its supervisor."""
    kit = load("teamkit")
    host = kit.load_host(host_file)
    namespace, group, _, _ = kit._names(host)

    def call(action: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        kernel = kit.client(host)
        try:
            return action(base.KernelBackend(kernel.request, namespace, group))
        finally:
            kernel.close()

    return (
        lambda: call(lambda b: b.needs()),
        lambda record_id, decision, comment: call(lambda b: b.decide(record_id, decision, comment)),
        lambda delivery, action: call(lambda b: b.dead_mail_action(delivery, action)),
    )


def fixture_source(path: Path) -> Callable[[], dict[str, Any]]:
    """A recorded overview, without the fixture's own data (`dashboard.EXTRAS`)."""
    view = base.FixtureBackend(json.loads(path.read_text())).overview()
    return lambda: view


FIXTURE_SETTINGS = Path(__file__).with_name("dashboard.settings.fixture.json")


def fixture_backend(
    pairs: list[tuple[str, Path]], preview_controls: bool = False, now: datetime | None = None
) -> TeamsBackend:
    """Teams read from recorded fixtures, `(name, file)` each: the overview, and whatever the
    fixture recorded for the mail view, member pages, run calls, replies and pause record.
    With `now`, each fixture is moved in time so that its `as_of` is `now` (`base.rebase`)."""
    fixtures = {}
    for name, path in pairs:
        document = json.loads(path.read_text(encoding="utf-8"))
        fixtures[name] = base.FixtureBackend(base.rebase(document, now) if now else document)
    boards = {
        n: boardlib.FixtureBoard(base, f.view, f.extras.get("board")) for n, f in fixtures.items()
    }
    return TeamsBackend(
        {n: f.overview for n, f in fixtures.items()},
        mails={n: f.mail for n, f in fixtures.items()},
        pauses={n: f.pause_record for n, f in fixtures.items()},
        guards={n: f.guard for n, f in fixtures.items()},
        details={n: f.detail for n, f in fixtures.items()},
        preview_controls=preview_controls,
        messengers={n: FixtureMessenger(f.recorded) for n, f in fixtures.items()},
        needs={n: f.needs for n, f in fixtures.items()},
        deciders={n: f.decide for n, f in fixtures.items()},
        dead_mailers={n: f.dead_mail_action for n, f in fixtures.items()},
        boards={n: (b.read, b.write) for n, b in boards.items()},
        # A paused fixture team shows these as its last known settings (read-only).
        snapshots={n: FIXTURE_SETTINGS for n in fixtures},
    )


def server(
    backend: TeamsBackend,
    port: int = DEFAULT_PORT,
    bind: str = base.LOOPBACK,
    users: Any = None,
    oidc: Any = None,
) -> Any:
    return base.server(backend, port, bind, static=STATIC, writable=False, users=users, oidc=oidc)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--teams", type=Path, help="the teams file, naming one host file each")
    source.add_argument("--fixtures", nargs="+", metavar="NAME=FILE", help="recorded overviews")
    parser.add_argument(
        "--preview-controls",
        action="store_true",
        help="with --fixtures, show the controls (they do nothing): for screenshots",
    )
    parser.add_argument(
        "--recorded-clock",
        action="store_true",
        help="with --fixtures, keep the recorded times (by default they move so as_of is now)",
    )
    parser.add_argument(
        "--users",
        type=Path,
        help="a host file of named users [{name, role: owner|viewer, token_hash}]; token login",
    )
    parser.add_argument(
        "--oidc",
        type=Path,
        help="an OIDC login host file (see dashboard_oidc.py); needs --users with `oidc` entries",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default=base.LOOPBACK, help="loopback only; others are refused")
    args = parser.parse_args(argv)
    try:
        if args.teams:
            kernels = {n: kernel_source(h) for n, h in read_teams(args.teams)}
            owner = {n: kernel_needs(h) for n, h in read_teams(args.teams)}
            backend = TeamsBackend(
                {n: read for n, (read, _) in kernels.items()},
                {n: mail for n, (_, mail) in kernels.items()},
                dict(read_teams(args.teams)),
                pauses={n: pause_source(h) for n, h in read_teams(args.teams)},
                guards={n: guard_source(h) for n, h in read_teams(args.teams)},
                details={n: kernel_detail(h) for n, h in read_teams(args.teams)},
                releases={n: kernel_release(h) for n, h in read_teams(args.teams)},
                wakers={n: kernel_wake(h) for n, h in read_teams(args.teams)},
                messengers={n: KernelMessenger(h) for n, h in read_teams(args.teams)},
                needs={n: read for n, (read, _, _) in owner.items()},
                deciders={n: decide for n, (_, decide, _) in owner.items()},
                dead_mailers={n: act for n, (_, _, act) in owner.items()},
                boards={n: boardlib.kernel_board(load, h) for n, h in read_teams(args.teams)},
                snapshots={n: h.parent / f"{n}.settings.json" for n, h in read_teams(args.teams)},
            )
        else:
            pairs = [(n, Path(f)) for n, _, f in (item.partition("=") for item in args.fixtures)]
            now = None if args.recorded_clock else datetime.now(UTC)
            backend = fixture_backend(pairs, args.preview_controls, now)
        users = base.Users.load(args.users) if args.users else None
        oidc = None
        if args.oidc:
            if users is None:
                raise DashboardError("oidc_needs_users")
            try:
                oidc = load("dashboard_oidc").Oidc.load(args.oidc)
            except Exception as error:
                raise DashboardError(str(getattr(error, "code", "invalid_oidc"))) from None
        httpd = server(backend, args.port, args.bind, users, oidc)
    except DashboardError as error:
        print(f"dashboard: {error.code}", file=sys.stderr)
        return 2
    print(f"dashboard on http://{base.LOOPBACK}:{httpd.server_port}/", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
