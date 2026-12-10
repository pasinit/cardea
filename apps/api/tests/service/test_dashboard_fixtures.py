"""The synthetic dashboard fixtures (deploy/team-kit/dashboard_fixtures.py): deterministic,
exactly the API's response shapes, demanding where it matters, and served by the fixture
backend the dashboard and its screenshots use."""

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from test_dashboard import KIT
from test_dashboard_teams import call, teams

from cardea.service.responses import (
    GroupOverview,
    MailMessage,
    NeedsOwnerDeadMail,
    NeedsOwnerItem,
    NeedsOwnerMail,
    StatusCall,
    StatusMailText,
    StatusMemory,
    StatusPermission,
    StatusRun,
)


def generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "dashboard_fixtures", KIT / "dashboard_fixtures.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEN = generator()
SCENARIOS = list(GEN.SCENARIOS)


def load(scenario: str) -> dict[str, Any]:
    path = KIT / GEN.PATTERN.format(scenario)
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def members(view: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for pool in view["pools"] for m in pool["members"]]


def test_the_same_seed_writes_the_same_bytes() -> None:
    for scenario in SCENARIOS:
        assert GEN.render(scenario, 7) == GEN.render(scenario, 7)
    assert GEN.render("busy", 7) != GEN.render("busy", 8)


def test_the_committed_fixtures_are_what_the_generator_writes(tmp_path: Path) -> None:
    # `make dashboard-fixtures` would leave no diff.
    for scenario in SCENARIOS:
        path = KIT / GEN.PATTERN.format(scenario)
        assert path.read_text(encoding="utf-8") == GEN.render(scenario), path.name
    assert GEN.main(["--check"]) == 0
    assert GEN.main(["--out", str(tmp_path)]) == 0
    assert GEN.main(["--check", "--out", str(tmp_path), "--seed", "1"]) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        GEN.PATTERN.format(s) for s in SCENARIOS
    )


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_fixture_has_the_api_response_shapes(scenario: str) -> None:
    document = load(scenario)
    extras = document.pop("fixture")
    GroupOverview.model_validate(document)
    for message in extras["mail"]:
        StatusMailText.model_validate(
            {"group": "g", "namespace": "n", "as_of": document["as_of"], "total": 1}
            | {"items": [message], "next": None}
        )
    for reply in extras["replies"]:
        MailMessage.model_validate(reply)
    for detail in extras["members"].values():
        for permission in detail["permissions"]:
            StatusPermission.model_validate(permission)
        StatusMemory.model_validate(detail["memory"])
        for run in detail["runs"]:
            StatusRun.model_validate(run)
    for task, calls in extras["calls"].items():
        assert any(r["task_id"] == task for d in extras["members"].values() for r in d["runs"])
        for one in calls:
            StatusCall.model_validate(one)
    assert set(extras["members"]) == {m["principal_id"] for m in members(document)}
    # The owner list in the kernel's own shapes (`GET .../needs-owner`): the dashboard sends
    # these ids back unchanged, so a fixture that drifts from them hides a refused action.
    for item in extras.get("needs", []):
        NeedsOwnerItem.model_validate(item, strict=True)
    mail = extras.get("needs_mail", {})
    for message in [*mail.get("questions", []), *mail.get("updates", [])]:
        NeedsOwnerMail.model_validate(message, strict=True)
    for dead in mail.get("dead_mail", []):
        NeedsOwnerDeadMail.model_validate(dead, strict=True)
    known = {"pause", "mail", "members", "calls", "replies", "needs", "needs_mail", "board"}
    assert set(extras) <= known
    if "board" in extras:
        posts = extras["board"]["posts"]
        assert {p["channel"] for p in posts} <= set(extras["board"]["channels"])
        assert all(set(p) == set(posts[0]) for p in posts)
        assert all(p["parent_id"] in {None, *(q["post_id"] for q in posts)} for p in posts)


def test_the_overview_agrees_with_the_recorded_runs_and_mail() -> None:
    for scenario in SCENARIOS:
        document = load(scenario)
        extras = document["fixture"]
        for m in members(document):
            runs = extras["members"][m["principal_id"]]["runs"]
            active = [r for r in runs if r["outcome"] is None]
            assert m["active_task_id"] == (active[0]["task_id"] if active else None)
            finished = [r for r in runs if r["outcome"] is not None]
            if finished:
                assert m["last_run"]["task_id"] == finished[0]["task_id"]
                assert m["last_run"]["finished_at"] == finished[0]["updated_at"]
        asked = {m["message_id"] for m in extras["mail"]}
        assert {i["message_id"] for i in document["supervisor_mail"]["items"]} <= asked
        times = [m["sent_at"] for m in extras["mail"]]
        assert times == sorted(times, reverse=True)  # newest first, as the kernel pages


def test_busy_is_demanding() -> None:
    view = load("busy")
    team = members(view)
    assert len(team) == 7
    assert [p["name"] for p in view["pools"]] == ["pm", "tl", "dev", "pe", "ux"]
    assert sum(1 for m in team if m["active_task_id"]) >= 3
    outcomes = {m["last_run"]["outcome"] for m in team if m["last_run"]}
    assert {"failed", "cancelled"} <= outcomes
    assert any(m["claims_truncated"] for m in team)
    work = view["collections"][0]
    assert work["total"] >= 40 and work["truncated"] > 0
    assert {"open", "ready", "in_progress", "in_review", "done", "blocked"} <= set(work["by_state"])
    assert any(c["status"] == "unavailable" for c in view["collections"])
    claimed = work["claimed"]
    assert {c["waiting_on"] for c in claimed} >= {"dev", "ux", "pe", "tl", "owner", "merger", None}
    titles = [c["title"] for c in claimed]
    assert None in titles and any(t and len(t) == GEN.TITLE_CHARS for t in titles)
    assert any(t and not t.isascii() for t in titles)
    now = datetime.fromisoformat(view["as_of"])
    stale = [now - datetime.fromisoformat(c["updated_at"]) for c in claimed]
    assert any(timedelta(hours=2) < s < timedelta(days=1) for s in stale)
    assert any(s > timedelta(days=2) for s in stale)
    assert any(a["state"] == "pending" for a in view["approvals"]["items"])
    assert any(a["dead"] for a in view["mailbox"]["addresses"])
    asked = view["supervisor_mail"]
    assert asked["unanswered"] > len(asked["items"]) == GEN.MAX_SUPERVISOR_MAIL
    assert any(len(i["preview"]) == GEN.PREVIEW_CHARS for i in asked["items"])
    spend = {a["account"]: a for a in view["spend"]["accounts"]}
    assert 0.9 * spend["group"]["usd"] < spend["group"]["used_usd"] < spend["group"]["usd"]
    assert spend["pool:dev"]["used_usd"] > spend["pool:dev"]["usd"]
    assert len(view["journal"]["events"]) == 20 and view["journal"]["truncated"] > 1000
    extras = view["fixture"]
    assert any(len(calls) > 20 for calls in extras["calls"].values())  # the calls list pages
    assert any(len(d["runs"]) > 20 for d in extras["members"].values())  # so do runs
    assert any(m["kind"] == "notice" for m in extras["mail"])


@pytest.mark.parametrize(
    ("scenario", "state"),
    [("busy", "running"), ("stalled", "stalled"), ("quiet", "idle"), ("paused", "paused")]
    + [("desk", "running")],
)
def test_each_scenario_reads_as_its_state(scenario: str, state: str) -> None:
    assert teams().base.team_state(load(scenario)) == state


def test_a_fixture_is_moved_to_now_keeping_its_ages() -> None:
    module = teams()
    view = load("busy")
    now = datetime(2030, 5, 6, 7, 8, 9, tzinfo=UTC)
    moved = module.base.rebase(view, now)
    assert moved["as_of"] == now.isoformat()
    before, after = view["collections"][0]["claimed"][0], moved["collections"][0]["claimed"][0]
    gap = datetime.fromisoformat(view["as_of"]) - datetime.fromisoformat(before["updated_at"])
    assert now - datetime.fromisoformat(after["updated_at"]) == gap
    windows = [e["window_key"] for e in moved["spend"]["expectations"]]
    assert windows == [e["window_key"] for e in view["spend"]["expectations"]]  # dates stay
    assert moved["fixture"]["mail"][0]["parts"] == view["fixture"]["mail"][0]["parts"]


def all_fixtures() -> list[tuple[str, Path]]:
    found = sorted(KIT.glob("dashboard.fixture*.json"))
    return [
        (p.name.removeprefix("dashboard.fixture").removesuffix(".json").strip(".") or "dev", p)
        for p in found
    ]


@pytest.mark.loopback
def test_every_fixture_renders_through_the_fixture_backend() -> None:
    backend = teams().fixture_backend(all_fixtures(), now=datetime.now(UTC))
    status, body = call(backend, "GET", "/api/status")
    assert status == 200
    shown = {t["name"]: t for t in body["teams"]}
    assert all("error" not in t and t["view"] for t in shown.values())
    assert all("fixture" not in t["view"] for t in shown.values())
    for name, _ in all_fixtures():
        team = shown[name]
        assert team["state"] in ("running", "stalled", "paused", "idle")
        for m in members(team["view"]):
            status, page = call(
                backend, "GET", f"/api/member?team={name}&member={m['principal_id']}"
            )
            assert status == 200 and page["member"] == m["principal_id"]
            for run in page["runs"][:1]:
                status, calls = call(
                    backend, "GET", f"/api/calls?team={name}&task={run['task_id']}"
                )
                assert status == 200 and "items" in calls
        status, mail = call(backend, "GET", f"/api/mail?team={name}")
        assert status == 200 and mail["total"] >= len(mail["items"])
        status, replies = call(backend, "GET", f"/api/team-replies?team={name}")
        assert status == 200 and isinstance(replies, list)
    assert shown["gen-paused"]["pause"]["since"] and shown["gen-paused"]["pause"]["reason"]


@pytest.mark.loopback
def test_the_busy_mail_view_filters_and_pages() -> None:
    backend = teams().fixture_backend([("busy", KIT / GEN.PATTERN.format("busy"))])
    status, first = call(backend, "GET", "/api/mail?team=busy&limit=20")
    assert status == 200 and len(first["items"]) == 20 and first["next"]
    StatusMailText.model_validate(first)
    _, second = call(backend, "GET", f"/api/mail?team=busy&limit=20&after={first['next']}")
    assert {m["message_id"] for m in first["items"]}.isdisjoint(
        m["message_id"] for m in second["items"]
    )
    _, mine = call(backend, "GET", "/api/mail?team=busy&member=web-team.dev.2&limit=50")
    assert 0 < mine["total"] < first["total"]
    item = next(m["item"] for m in first["items"] if m["item"])
    _, about = call(
        backend, "GET", f"/api/mail?team=busy&item={item['collection']}/{item['record_id']}"
    )
    assert about["items"] and all(m["item"] == item for m in about["items"])
    _, replies = call(backend, "GET", "/api/team-replies?team=busy")
    assert replies and all(r["to"] == {"instance": GEN.SUPERVISOR} for r in replies)
