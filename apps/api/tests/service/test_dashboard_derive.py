"""The dashboard's derived views (deploy/team-kit/dashboard_derive.py): a team's health, repeated
failures grouped into one line, the updates folded into a digest, names and titles instead of
addresses and record ids. All of it is computed by the server, from the overview's own clock."""

import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any, cast

import pytest
from test_dashboard import KIT
from test_dashboard_teams import call, teams

NOW = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
APPROVE = (
    "TL status: PR #12 and PR #14 are green, but vcs.review APPROVE is refused on this host "
    "(approve_refused), so I cannot approve them."
)
READ = "Principal engineer: vcs.read_change on PR #12 returned 403 (the token cannot read it)."
READ_CODED = "Principal engineer: vcs.read_change returned 403 (host_refused: no access)."


def derive() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dashboard_derive", KIT / "dashboard_derive.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


D = derive()


def load(name: str) -> dict[str, Any]:
    """A committed fixture by name; the empty name is the first one, `dashboard.fixture.json`."""
    path = KIT / (f"dashboard.fixture.{name}.json" if name else "dashboard.fixture.json")
    document = json.loads(path.read_text())
    return cast(dict[str, Any], document)


def view_of(name: str) -> dict[str, Any]:
    found = load(name)
    found.pop("fixture", None)
    return found


def update(text: str, hours_ago: float, sender: str = "g.tl.0", key: str = "") -> dict[str, Any]:
    at = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {
        "message_id": key or f"m-{hours_ago}-{sender}",
        "sender": sender,
        "title": text,
        "created_at": at,
    }


def small_view(**changes: Any) -> dict[str, Any]:
    """A two-member team `g`, one developer running or not, as the kernel's overview says."""
    member = {"state": "active", "disabled": False, "claims": [], "last_run": None}
    view = {
        "group": "g",
        "namespace": "n",
        "state": "active",
        "as_of": NOW.isoformat(),
        "pools": [
            {
                "name": "tl",
                "members": [
                    {
                        **member,
                        "principal_id": "g.tl.0",
                        "pool": "tl",
                        "ordinal": 0,
                        "active_task_id": None,
                    }
                ],
            },
            {
                "name": "dev",
                "members": [
                    {
                        **member,
                        "principal_id": "g.dev.0",
                        "pool": "dev",
                        "ordinal": 0,
                        "active_task_id": "t1",
                    },
                    {
                        **member,
                        "principal_id": "g.dev.1",
                        "pool": "dev",
                        "ordinal": 1,
                        "active_task_id": None,
                    },
                ],
            },
        ],
        "collections": [],
        "mailbox": {"addresses": []},
        "approvals": {"items": []},
        "spend": {"accounts": []},
        "supervisor_mail": {"unanswered": 0, "items": []},
        "journal": {"events": []},
    }
    return {**view, **changes}


def test_spans_read_as_minutes_hours_and_days() -> None:
    texts = [
        D.span_text(timedelta(minutes=m)) for m in (0, 5, 59, 60, 90, 18 * 60, 47 * 60, 49 * 60)
    ]
    assert texts == ["1 min", "5 min", "59 min", "1 h", "2 h", "18 h", "47 h", "2 d"]


def test_a_failure_reported_again_and_again_is_one_line_with_a_count_and_span() -> None:
    people = D.Roster(small_view())
    updates = [update(APPROVE, h) for h in (1, 3, 5, 9)] + [
        update("PM status: all quiet.", 2, "g.pm.0")
    ]
    found = D.failures(updates, NOW, people)
    assert len(found) == 1
    block = found[0]
    assert block["code"] == "approve_refused" and block["count"] == 4 and block["span"] == "8 h"
    assert block["summary"] == "review approval refused" and block["blocking"] is True
    assert [w["name"] for w in block["who"]] == ["Team lead"]
    assert D.headline_of(block) == "Review approval refused ×4 in 8 h"


def test_a_tool_answer_joins_the_failure_code_another_message_names() -> None:
    updates = [
        update(READ_CODED, 1, "g.dev.0"),
        update(READ, 4, "g.dev.1"),
        update(READ, 8, "g.dev.1"),
    ]
    found = D.failures(updates, NOW, D.Roster(small_view()))
    assert [(f["code"], f["count"]) for f in found] == [("host_refused", 3)]
    # Without any message naming the code, the tool and its status are the key.
    alone = D.failures([update(READ, 1), update(READ, 2)], NOW, D.Roster(small_view()))
    assert alone[0]["code"] == "vcs.read_change 403"
    assert alone[0]["summary"] == "vcs.read_change refused (403)" and alone[0]["blocking"] is False


def test_a_failure_is_a_block_only_when_repeated_and_still_going_on() -> None:
    people = D.Roster(small_view())
    twice = D.failures([update(APPROVE, 1), update(APPROVE, 2)], NOW, people)
    assert twice[0]["count"] == 2 and twice[0]["blocking"] is False
    once = D.failures([update(APPROVE, 1)], NOW, people)
    assert once == []
    old = D.failures([update(APPROVE, h) for h in (20, 24, 30)], NOW, people)
    assert old[0]["count"] == 3 and old[0]["blocking"] is False  # last report 20 h ago
    ancient = D.failures([update(APPROVE, h) for h in (80, 90, 100)], NOW, people)
    assert ancient == []  # older than the look-back is history, not a pattern


def test_members_failing_the_same_way_are_one_failure() -> None:
    view = small_view()
    failed = {
        "outcome": "failed",
        "failure_code": "attempt_timeout",
        "finished_at": NOW.isoformat(),
    }
    for pool in view["pools"]:
        for member in pool["members"]:
            member["last_run"] = dict(failed)
    found = D.failing_runs(view, NOW, D.Roster(view))
    assert len(found) == 1 and found[0]["count"] == 3 and found[0]["blocking"] is True
    assert found[0]["summary"] == "run timed out"
    one = small_view()
    one["pools"][0]["members"][0]["last_run"] = dict(failed)
    assert D.failing_runs(one, NOW, D.Roster(one)) == []


def test_health_is_paused_blocked_stalled_running_or_idle() -> None:
    needs = {
        "updates": [update(APPROVE, h) for h in (1, 3, 5)],
        "questions": [],
        "items": [],
        "dead_mail": [],
    }
    blocked = D.health(small_view(), "running", needs)
    assert blocked["level"] == "blocked"
    assert blocked["headline"] == "Review approval refused ×3 in 4 h"
    assert [b["code"] for b in blocked["blockers"]] == ["approve_refused"]
    # Pausing is the owner's doing: a paused team is not blocked, however much it reported.
    assert D.health(small_view(), "paused", needs)["level"] == "paused"
    running = D.health(small_view(), "running")
    assert running["level"] == "running" and running["headline"] == "1 of 3 working"
    view = small_view()
    view["pools"][1]["members"][0]["active_task_id"] = None
    assert D.health(view, "idle")["level"] == "idle"
    view["mailbox"] = {
        "addresses": [{"address": "g.dev.0", "pending": 2, "in_flight": 1, "dead": 0}]
    }
    stalled = D.health(view, "stalled")
    assert (
        stalled["level"] == "stalled"
        and stalled["headline"] == "Nothing is running, 3 messages waiting"
    )
    # Mail that could not be delivered is for the owner to settle, not a stall.
    view["mailbox"] = {
        "addresses": [{"address": "g.dev.0", "pending": 0, "in_flight": 0, "dead": 4}]
    }
    assert D.health(view, "stalled")["level"] == "idle"


def test_what_waits_on_the_owner_is_counted_by_kind() -> None:
    view = small_view(
        approvals={"items": [{"state": "pending", "operation": "x"}, {"state": "done"}]}
    )
    needs: dict[str, Any] = {
        "questions": [{}, {}],
        "items": [{}],
        "dead_mail": [{}] * 3,
        "updates": [],
    }
    assert D.health(view, "running", needs)["needs"] == {
        "questions": 2,
        "items": 1,
        "dead_mail": 3,
        "approvals": 1,
        "total": 6,  # approvals are shown with the team, not counted on the owner's list
    }
    # Without the owner's list, the overview's own counts stand in.
    view["supervisor_mail"] = {"unanswered": 5, "items": []}
    assert D.health(view, "running")["needs"]["questions"] == 5


def test_a_collection_without_states_is_a_count_not_a_column_of_null() -> None:
    view = small_view(
        collections=[
            {
                "name": "work",
                "status": "ok",
                "total": 5,
                "by_state": {"open": 2, "done": 3},
                "claimed": [],
            },
            {
                "name": "decisions",
                "status": "ok",
                "total": 99,
                "by_state": {"null": 99},
                "claimed": [],
            },
            {"name": "empty", "status": "ok", "total": 0, "by_state": {}, "claimed": []},
            {"name": "broken", "status": "error"},
        ]
    )
    work = D.work(view, {}, D.Roster(view))
    by_name = {w["name"]: w for w in work}
    assert by_name["work"]["stateful"] and [s["count"] for s in by_name["work"]["stats"]] == [
        2,
        0,
        0,
        3,
    ]
    assert by_name["decisions"]["stateful"] is False and by_name["decisions"]["total"] == 99
    assert "states" not in by_name["decisions"] and "Null" not in json.dumps(by_name["decisions"])
    assert by_name["empty"]["stateful"] is False
    assert by_name["broken"]["available"] is False


def test_work_in_flight_has_titles_holders_turns_and_what_is_stuck() -> None:
    claimed = {
        "record_id": "rec-" + "a" * 32,
        "title": "Fix the importer",
        "state": "in_review",
        "holder": "g.dev.1",
        "waiting_on": "pe",
        "waiting_since": (NOW - timedelta(hours=5)).isoformat(),
        "updated_at": (NOW - timedelta(hours=5)).isoformat(),
    }
    fresh = {
        **claimed,
        "record_id": "rec-" + "b" * 32,
        "title": None,
        "state": "in_progress",
        "waiting_on": None,
        "waiting_since": None,
        "updated_at": NOW.isoformat(),
    }
    view = small_view(
        collections=[
            {
                "name": "work",
                "status": "ok",
                "total": 2,
                "claimed": [fresh, claimed],
                "by_state": {"in_review": 1, "in_progress": 1},
            }
        ]
    )
    flight = D.work(view, {}, D.Roster(view))[0]["in_flight"]
    assert [i["title"] for i in flight] == [
        "Fix the importer",
        "Untitled item",
    ]  # longest wait first
    assert (
        flight[0]["holder"]["name"] == "Developer 2"
        and flight[0]["waiting_name"] == "Principal engineer"
    )
    assert flight[0]["stuck"] is True and flight[1]["stuck"] is False
    assert flight[0]["record_id"] == "rec-" + "a" * 32  # for the release button, never shown


def test_record_ids_become_titles_and_a_clipped_sentence_ends_at_a_word() -> None:
    known = {"rec-" + "c" * 32: "Retry the webhook"}
    text = D.tidy("Item rec-" + "c" * 32 + " is ready; also rec-" + "d" * 32 + " waits.", known)
    assert text == "Item “Retry the webhook” is ready; also rec-dddddddd waits."
    clipped = D.tidy("word " * 39 + "and then the kernel cut the sen", known)  # 200 characters
    assert clipped.endswith("cut the…") and "sen" not in clipped.split()[-1]
    assert D.tidy("x" * 195 + " done.").endswith("done.")  # a finished sentence is left alone
    assert D.tidy("A whole sentence.   Two spaces.") == "A whole sentence. Two spaces."


def test_the_digest_folds_a_repeated_update_and_drops_the_role_prefix() -> None:
    people = D.Roster(small_view())
    updates = [update(APPROVE, h) for h in (1, 3, 5)] + [
        update("TL: filed the follow-up item and assigned it.", 2),
        update("Dev: the importer moved, please rebase.", 4, "g.dev.0"),
    ]
    found = D.digest(updates, people, {})
    assert found["total"] == 5
    assert [(g["who"]["name"], g["count"]) for g in found["groups"]] == [
        ("Team lead", 3),
        ("Team lead", 1),
        ("Developer 1", 1),
    ]
    assert found["groups"][0]["text"].startswith("PR #12 and PR #14 are green")
    assert found["groups"][0]["first_at"] < found["groups"][0]["last_at"]
    assert found["groups"][2]["who"]["name"] == "Developer 1"
    assert all(not g["text"].lower().startswith(("tl:", "dev:")) for g in found["groups"])


def test_names_stand_in_for_addresses() -> None:
    people = D.Roster(small_view())
    assert people.who("g.tl.0")["name"] == "Team lead"
    assert people.who("g.dev.1")["name"] == "Developer 2"
    assert people.who("g.dev")["name"] == "Developer"
    assert people.who("runtime")["name"] == "System"
    assert people.who("elsewhere.ops.3")["name"] == "3"


def test_the_roster_says_what_each_member_does_by_title() -> None:
    view = small_view()
    view["pools"][1]["members"][0]["claims"] = ["work/rec-" + "e" * 32]
    view["pools"][1]["members"][1]["last_run"] = {
        "outcome": "failed",
        "failure_code": "budget_exceeded",
        "finished_at": NOW.isoformat(),
    }
    rows = D.roster(view, {"rec-" + "e" * 32: "Ship the fix"})
    by_id = {r["id"]: r for r in rows}
    assert (
        by_id["g.dev.0"]["status"] == "working" and by_id["g.dev.0"]["working_on"] == "Ship the fix"
    )
    assert (
        by_id["g.dev.1"]["last_run"]["failed"]
        and by_id["g.dev.1"]["last_run"]["words"] == "spending limit hit"
    )
    assert by_id["g.tl.0"]["last_run"] is None


def test_the_journal_is_plain_words_without_cursors_or_hex_ids() -> None:
    view = view_of("gen-blocked")
    titles = D.titles_of(view)
    events = D.recent(view, titles, D.Roster(view))
    assert 0 < len(events) <= 10
    text = json.dumps(events)
    assert "cardea." not in text and "rec-" not in text and "cursor" not in text
    assert {"at", "what", "about", "by"} == set(events[0])


@pytest.mark.parametrize(
    "name", ["", "paused", "stalled", "aerarium", "gen-busy", "gen-quiet", "gen-desk"]
)
def test_every_fixture_gets_a_health_without_breaking_the_overview(name: str) -> None:
    document = load(name)
    extras = document.pop("fixture", {})
    needs = {"updates": [], "questions": [], "items": extras.get("needs", []), "dead_mail": []}
    found = D.report(document, "running", needs, None)
    assert set(found) == {"health", "roster", "work", "recent"}
    assert found["health"]["level"] in {"running", "idle", "stalled", "blocked"}
    assert found["health"]["members"]["total"] == len(found["roster"])
    json.dumps(found)


@pytest.mark.loopback
def test_the_status_route_adds_health_roster_work_and_recent_to_each_team() -> None:
    module = teams()
    backend = module.fixture_backend(
        [
            ("blocked", KIT / "dashboard.fixture.gen-blocked.json"),
            ("busy", KIT / "dashboard.fixture.gen-busy.json"),
            ("paused", KIT / "dashboard.fixture.gen-paused.json"),
        ],
        now=NOW,
    )
    status, body = call(backend, "GET", "/api/status")
    assert status == 200
    found = {t["name"]: t for t in body["teams"]}
    blocked = found["blocked"]
    assert blocked["state"] in {"running", "stalled", "idle"}  # the old field is unchanged
    assert blocked["health"]["level"] == "blocked"
    assert [b["code"] for b in blocked["health"]["blockers"]] == ["approve_refused", "host_refused"]
    assert blocked["health"]["blockers"][0]["count"] == 9
    assert blocked["health"]["headline"] == "Review approval refused ×9 in 16 h · 1 more"
    assert found["paused"]["health"]["level"] == "paused" and found["paused"]["pause"]["reason"]
    assert found["busy"]["health"]["level"] in {"running", "idle", "stalled"}
    states = {w["name"]: w["stateful"] for w in blocked["work"]}
    assert states == {"work": True, "decisions": False}
    assert all(p["name"] and "." not in p["name"] for p in blocked["roster"])


@pytest.mark.loopback
def test_the_needs_route_adds_blockers_a_digest_and_names() -> None:
    module = teams()
    backend = module.fixture_backend(
        [("blocked", KIT / "dashboard.fixture.gen-blocked.json")], now=NOW
    )
    status, body = call(backend, "GET", "/api/needs")
    assert status == 200
    team = body["teams"][0]
    assert body["blocked"][0]["team"] == "blocked"
    assert body["blocked"][0]["headline"].startswith("Review approval refused ×9 in 16 h")
    assert body["count"] == 1 and team["questions"][0]["who"]["name"] == "Team lead"
    assert team["questions"][0]["text"].startswith("Can you check the repository token")
    digest = team["digest"]
    assert digest["total"] == 16 and len(digest["groups"]) == 4
    folded = [g for g in digest["groups"] if g["count"] > 1]
    assert {g["who"]["name"] for g in folded} == {"Team lead", "Principal engineer"}
    # The original fields stay as the kernel gave them.
    assert team["updates"][0]["sender"] and "title" in team["updates"][0]


@pytest.mark.loopback
def test_a_paused_team_is_not_blocked_on_the_needs_route() -> None:
    module = teams()
    document = load("gen-blocked")
    for pool in document["pools"]:
        for member in pool["members"]:
            member["disabled"] = True
    path = KIT / "dashboard.fixture.gen-blocked.json"
    backend = module.fixture_backend([("blocked", path)], now=NOW)
    backend.sources["blocked"] = lambda: {k: v for k, v in document.items() if k != "fixture"}
    status, body = call(backend, "GET", "/api/needs")
    assert status == 200 and body["blocked"] == [] and body["teams"][0]["blockers"] == []
    assert call(backend, "GET", "/api/status")[1]["teams"][0]["health"]["level"] == "paused"


def readable(found: Any) -> str:
    """What a reader could see in a derived view: it without the ids kept for the buttons."""
    if isinstance(found, dict):
        shown = {k: readable(v) for k, v in found.items() if k not in ("record_id", "id", "raw")}
        return " ".join(shown.values())
    if isinstance(found, list):
        return " ".join(readable(v) for v in found)
    return str(found)


@pytest.mark.parametrize("name", ["", "stalled", "aerarium", "gen-busy", "gen-desk", "gen-blocked"])
def test_nothing_a_reader_sees_is_a_record_id_a_null_state_or_a_raw_event(name: str) -> None:
    document = load(name)
    extras = document.pop("fixture", {})
    needs = {**extras.get("needs_mail", {}), "items": extras.get("needs", [])}
    shown = readable(D.report(document, "running", needs, None))
    shown += readable(D.needs_view(document, needs))
    assert not re.search(r"rec-[0-9a-f]{12,}", shown), name
    assert "Null" not in shown and "null" not in shown.lower().split()
    assert "cardea." not in shown and not re.search(r"\.\d{6}\+00:00", shown)


@pytest.mark.loopback
def test_both_pages_load_the_shared_script_and_it_is_served() -> None:
    for page, own in (
        ("dashboard_teams.html", "dashboard_teams.js"),
        ("dashboard_needs.html", "dashboard_needs.js"),
    ):
        html = (KIT / page).read_text()
        assert html.index('src="/dashboard_common.js"') < html.index(f'src="/{own}"')
    status, script = call(teams().TeamsBackend({}), "GET", "/dashboard_common.js")
    assert status == 200 and "function ago" in str(script)


def test_the_needs_page_acts_inline_and_folds_updates() -> None:
    script = (KIT / "dashboard_needs.js").read_text()
    for text in (
        "/api/decide",
        "/api/team-message",
        "/api/dead-mail",
        "Request changes",
        "Retry",
        "Discard",
        "first sent",
        "Show ${hidden.length} more",
        "data.blocked",
    ):
        assert text in script
    assert "innerHTML" not in script and "item.kind" not in script


def sent(text: str, hours_ago: float, key: str) -> dict[str, Any]:
    """An unanswered message to the owner as the overview lists it."""
    at = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {"message_id": key, "from": "g.tl.0", "sent_at": at, "preview": text}


def test_a_paused_team_is_paused_whatever_it_reported_and_keeps_what_blocked_it() -> None:
    # A paused team's owner list is refused by the kernel; its overview still names the mail.
    items = [sent(APPROVE, h, f"m{h}") for h in (1, 3, 5)]
    view = small_view(supervisor_mail={"unanswered": 3, "items": items})
    assert D.supervisor_updates(view)[0] == {
        "message_id": "m1",
        "sender": "g.tl.0",
        "title": APPROVE,
        "created_at": items[0]["sent_at"],
    }
    found = D.health(
        view, "paused", None, {"since": "2026-12-01T12:00:00+00:00", "reason": "token"}
    )
    assert found["level"] == "paused" and found["headline"] == "Paused"
    assert found["blockers"] == [] and [b["code"] for b in found["was_blocked"]] == [
        "approve_refused"
    ]
    assert found["was_blocked_headline"] == "Review approval refused ×3 in 4 h"
    assert found["members"]["working"] == 0  # the kernel cancelled the runs
    # A pause answers no question: what waits on the owner still counts (here, the overview's
    # three unanswered messages, which stand in when the owner list is not read).
    assert found["needs"]["questions"] == 3 and found["needs"]["total"] == 3
    assert found["pause"]["reason"] == "token"
    # The same team running is blocked, and was_blocked is empty.
    running = D.health(view, "running", None)
    assert running["level"] == "blocked" and running["was_blocked"] == []
    quiet = D.health(small_view(), "paused")
    assert quiet["was_blocked"] == [] and quiet["was_blocked_headline"] is None


@pytest.mark.loopback
def test_a_halted_team_is_paused_on_both_routes_and_says_what_blocked_it() -> None:
    # The fixture is `teamkit pause` after a block: supervisor disabled, members enabled, the
    # group active, the owner list refused. Nothing in its overview says paused.
    document = load("gen-halted")
    document.pop("fixture")
    assert document["state"] == "active"
    assert not any(m["disabled"] for p in document["pools"] for m in p["members"])
    path = KIT / "dashboard.fixture.gen-halted.json"
    backend = teams().fixture_backend(
        [("halted", path), ("blocked", KIT / "dashboard.fixture.gen-blocked.json")], now=NOW
    )
    status, body = call(backend, "GET", "/api/status")
    halted, blocked = body["teams"]
    assert status == 200 and halted["state"] == "paused" and halted["paused"] is True
    assert halted["pause"]["reason"].startswith("Reviews cannot proceed")
    assert halted["health"]["level"] == "paused" and halted["health"]["blockers"] == []
    assert halted["health"]["was_blocked_headline"].startswith("Review approval refused ×9 in 16 h")
    assert blocked["health"]["level"] == "blocked" and blocked["paused"] is False
    status, body = call(backend, "GET", "/api/needs")
    team = body["teams"][0]
    assert status == 200 and "error" not in team and team["paused"] is True
    assert team["blockers"] == [] and team["was_blocked"][0]["code"] == "approve_refused"
    # What waits on the owner is still listed: a pause answers nothing and settles no mail.
    assert len(team["questions"]) == 1 and len(team["dead_mail"]) == 1 and len(team["items"]) == 1
    assert team["digest"]["groups"]
    assert body["count"] == 3  # halted: a question and an item, blocked: a question
    assert halted["health"]["needs"] == {
        "questions": 1,
        "items": 1,
        "dead_mail": 1,
        "approvals": 0,
        "total": 3,
    }
    assert [p["team"] for p in body["paused"]] == ["halted"]
    assert body["paused"][0]["was_blocked"].startswith("Review approval refused")
    assert [b["team"] for b in body["blocked"]] == ["blocked"]  # a paused team is not blocked
    assert call(
        backend,
        "POST",
        "/api/team-message",
        {"team": "halted", "to": {"pool": "dev"}, "text": "x", "client_key": "k"},
    )[0] in (404, 409)


def test_a_stall_always_says_who_waits_and_never_no_cause_reported() -> None:
    view = {
        "group": "g",
        "pools": [{"name": "dev", "members": [{"principal_id": "g.dev.0", "ordinal": 0}]}],
        "mailbox": {"addresses": [{"address": "g.dev.0", "pending": 1, "in_flight": 0, "dead": 0}]},
    }
    people = D.Roster(view)
    assert D.stall_why(view, people, "unknown") == (
        "Message waiting for Developer; no wake-up is pending."
    )
    assert (
        D.stall_why(view, people, None) == "Message waiting for Developer; no wake-up is pending."
    )
    assert "next trigger" in D.stall_why(view, people, "waiting_trigger")
    assert D.stall_why(view, people, "budget_exhausted") is None
    assert D.stall_why({"mailbox": {"addresses": []}}, people, "unknown") == (
        "Cause unknown. Check again in a few minutes."
    )


def test_a_stall_names_the_member_to_wake_and_how_old_the_oldest_message_is() -> None:
    view = {
        "group": "g",
        "pools": [
            {
                "name": "dev",
                "members": [
                    {"principal_id": "g.dev.1", "ordinal": 1},
                    {"principal_id": "g.dev.0", "ordinal": 0},
                ],
            }
        ],
        "mailbox": {
            "addresses": [
                {"address": "g.dev", "pending": 1, "in_flight": 0, "oldest_at": "2026-12-14T10"},
                {"address": "g.dev.1", "pending": 1, "in_flight": 0, "oldest_at": "2026-12-14T09"},
            ]
        },
    }
    people = D.Roster(view)
    assert D.wake_target(view, people) == {"member": "g.dev.0", "name": "Developer 1"}
    assert D.oldest_waiting(view) == "2026-12-14T09"
    holder = {"holder": "g.dev.1"}
    assert D.stall_why(view, people, "stopped_claim", holder) == (
        "Developer 2 holds a claim but has stopped."
    )
    assert "No trigger is set for" in str(D.stall_why(view, people, "no_trigger"))
    assert "run cap" in str(D.stall_why(view, people, "run_cap"))
    assert D.wake_target({"group": "g", "mailbox": {"addresses": []}}, people) is None
