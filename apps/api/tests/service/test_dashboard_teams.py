"""The multi-team dashboard (deploy/team-kit/dashboard_teams.py): read-only, loopback-only,
one team failing does not hide the others, and no credential reaches the page."""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from test_dashboard import CSS, KIT, Supervisor, fixture
from test_dashboard import call as raw_call
from test_team_status import message as plant
from test_team_status import setup, team

from cardea.service.client import ClientError
from cardea.service.kernel import Kernel

__all__ = ["setup", "team"]  # the fixtures the tests below ask for

TOKEN = "s3cr3t-token-value"


def call(
    backend: Any,
    method: str,
    path: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    return raw_call(backend, method, path, body, headers, build=teams().server)


def teams() -> Any:
    spec = importlib.util.spec_from_file_location("dashboard_teams", KIT / "dashboard_teams.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def aerarium() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((KIT / "dashboard.fixture.aerarium.json").read_text()))


def backend(**extra: Any) -> Any:
    module = teams()
    sources = {"dev": lambda: fixture(), "aerarium": lambda: aerarium(), **extra}
    return module.TeamsBackend(sources)


@pytest.mark.loopback
def test_two_teams_render_side_by_side() -> None:
    result = call(backend(), "GET", "/api/status")
    assert result[0] == 200
    names = [t["name"] for t in result[1]["teams"]]
    assert names == ["dev", "aerarium"]
    assert result[1]["teams"][0]["view"] == fixture()
    assert result[1]["teams"][1]["view"]["group"] == "aerarium-team"
    status, page = call(backend(), "GET", "/")
    assert status == 200 and '<script src="/dashboard_teams.js">' in page
    script = (KIT / "dashboard_teams.js").read_text()
    assert "innerHTML" not in script
    assert "display: flex" in (KIT / "dashboard_teams.html").read_text()


@pytest.mark.loopback
def test_every_page_links_the_one_shared_stylesheet() -> None:
    status, css = call(backend(), "GET", "/dashboard.css")
    assert status == 200 and "box-sizing" in str(css)
    pages = sorted(KIT.glob("dashboard_*.html"))
    assert len(pages) >= 5
    for path in pages:
        page = path.read_text()
        # Linked before the page's own <style>, so a page can still refine it.
        link = page.index('<link rel="stylesheet" href="/dashboard.css">')
        assert link < page.index("<style>"), path.name


def raising(error: Exception) -> Any:
    def read() -> dict[str, Any]:
        raise error

    return read


@pytest.mark.loopback
def test_an_unreachable_team_shows_an_error_and_hides_nothing() -> None:
    down = backend(aerarium=raising(OSError(f"connect failed, Bearer {TOKEN}")))
    status, body = call(down, "GET", "/api/status")
    assert status == 200
    dev, other = body["teams"]
    assert dev["view"] == fixture() and "error" not in dev
    assert other == {"name": "aerarium", "error": "unreachable", "controls": False}
    refused = backend(dev=raising(ClientError("forbidden", 403)))
    teams_ = call(refused, "GET", "/api/status")[1]["teams"]
    assert teams_[0]["error"] == "forbidden" and teams_[1]["view"] == aerarium()


@pytest.mark.loopback
def test_no_token_appears_in_any_output() -> None:
    down = backend(
        aerarium=raising(ClientError(f"Bearer {TOKEN}", 401)),
        third=raising(RuntimeError(TOKEN)),
    )
    outputs = [call(down, "GET", path)[1] for path in ("/", "/dashboard_teams.js", "/api/status")]
    assert all(TOKEN not in json.dumps(o) for o in outputs)
    assert call(down, "GET", "/api/status")[1]["teams"][1]["error"] == "unreachable"
    # The page code has no path for a credential: one request helper, one place that fetches.
    script = (KIT / "dashboard_teams.js").read_text()
    common = (KIT / "dashboard_common.js").read_text()
    assert common.count("fetch(") == 1 and "fetch(" not in script
    for code in (script, common):
        assert "token" not in code.lower()
        assert "authorization" not in code.lower() and "bearer" not in code.lower()


@pytest.mark.loopback
def test_the_page_is_read_only() -> None:
    b = backend()
    for method in ("POST", "PUT", "DELETE"):
        assert call(b, method, "/api/message", {"role": "dev"})[0] in (404, 501)
    page = (KIT / "dashboard_teams.html").read_text()
    body = page.split("</nav>", 1)[1]  # past the shared nav, the one link is the Needs-you tile
    assert "<form" not in page and body.count("<a ") == 1 and 'href="/needs"' in body
    assert page.count("<a ") == 4  # Teams, Needs you and Settings in the nav, and that tile
    common = (KIT / "dashboard_common.js").read_text()
    assert common.count("fetch(") == 1 and 'request("POST"' in common  # one request helper
    assert "method:" not in (KIT / "dashboard_teams.js").read_text()
    valid = {"team": "dev", "to": {"pool": "dev"}, "text": "hi", "client_key": "k1"}
    assert call(b, "POST", "/api/team-message", valid)[0] == 404  # no messenger set up
    assert call(b, "GET", "/api/status", headers={"Host": "evil.example"})[0] == 403


class Messenger:
    def __init__(self) -> None:
        self.sent: list[tuple[dict[str, str], str, str]] = []

    def send_to(self, to: dict[str, str], text: str, key: str) -> dict[str, Any]:
        self.sent.append((to, text, key))
        return {"message_id": "m1"}

    def replies(self) -> list[dict[str, Any]]:
        return [{"sender_id": "dev-team.pm.0", "parts": [{"text": "ok"}]}]


@pytest.mark.loopback
def test_the_message_box_sends_to_a_pool_or_member_and_refuses_while_paused() -> None:
    module = teams()
    mess = Messenger()
    b = module.TeamsBackend({"dev": lambda: fixture()}, messengers={"dev": mess})
    group = fixture()["group"]
    body = {"team": "dev", "to": {"pool": "dev"}, "text": "hello", "client_key": "dash-1"}
    assert call(b, "POST", "/api/team-message", body)[0] == 201
    assert mess.sent[-1] == ({"pool": f"{group}.dev"}, "hello", "dash-1")
    member = {**body, "to": {"instance": "dev-team.pm.0"}}
    assert call(b, "POST", "/api/team-message", member)[0] == 201
    assert mess.sent[-1][0] == {"instance": "dev-team.pm.0"}
    for bad, code in (
        ({**body, "to": {"pool": "nope"}}, 404),
        ({**body, "to": {"instance": "nobody"}}, 404),
        ({**body, "text": "  "}, 400),
        ({**body, "client_key": "a b"}, 400),
        ({**body, "team": "other"}, 404),
        ({"team": "dev"}, 400),
    ):
        assert call(b, "POST", "/api/team-message", bad)[0] == code
    status, found = call(b, "GET", "/api/team-replies?team=dev")
    assert status == 200 and found[0]["sender_id"] == "dev-team.pm.0"
    assert call(b, "GET", "/api/team-replies?team=other")[0] == 404
    paused = {**fixture(), "state": "paused"}
    p = module.TeamsBackend({"dev": lambda: paused}, messengers={"dev": mess})
    count = len(mess.sent)
    assert call(p, "POST", "/api/team-message", body) == (409, {"code": "team_paused"})
    assert len(mess.sent) == count


@pytest.mark.loopback
def test_a_disabled_supervisor_is_a_paused_team_though_the_overview_is_served(
    team: tuple[Kernel, str, str],
) -> None:
    # `teamkit pause` disables only the supervisor. The kernel still serves it the overview, in
    # which members are enabled and the group is active, so only the group read tells.
    kernel, _, _ = team
    module = teams()
    sup = Supervisor(kernel, "sup-eng")
    read = module.base.KernelBackend(sup.request, "eng", "eng-team")

    def group() -> Any:
        return sup.request("GET", "/groups/eng-team", params={"namespace": "eng"})

    backend = module.TeamsBackend({"eng": read.overview}, guards={"eng": group})
    running = call(backend, "GET", "/api/status")[1]["teams"][0]
    assert running["state"] != "paused" and running["paused"] is False
    assert running["health"]["level"] != "paused"
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE principals SET disabled=1 WHERE principal_id='sup-eng'")
    assert read.overview()["group"] == "eng-team"  # still served to a disabled supervisor
    assert module.base.team_state(read.overview()) != "paused"  # ... and says nothing of it
    found = call(backend, "GET", "/api/status")[1]["teams"][0]
    assert found["state"] == "paused" and found["paused"] is True and "error" not in found
    assert found["health"]["level"] == "paused"
    assert found["view"]["group"] == "eng-team" and "pause" in found
    # The owner's list is a read the kernel still serves a disabled supervisor; its actions it
    # refuses. So a paused team's questions are listed, and answering them waits for the resume.
    path = "/groups/eng-team/needs-owner"
    assert sup.request("GET", path, params={"namespace": "eng"})["items"] == []
    with pytest.raises(ClientError) as refused:
        sup.request(
            "POST", f"{path}/dead-mail/1", params={"namespace": "eng"}, json={"action": "retry"}
        )
    assert refused.value.code == "principal_disabled"
    listed = module.TeamsBackend(
        {"eng": read.overview}, needs={"eng": read.needs}, guards={"eng": group}
    )
    owner = call(listed, "GET", "/api/needs")[1]["teams"][0]
    assert owner["paused"] is True and "error" not in owner and owner["blockers"] == []
    # Another principal, refused for another reason, is not read as paused.
    other = module.TeamsBackend(
        {"eng": read.overview},
        guards={
            "eng": lambda: Supervisor(kernel, "sup-desk").request(
                "GET", "/groups/eng-team", params={"namespace": "eng"}
            )
        },
    )
    assert call(other, "GET", "/api/status")[1]["teams"][0]["state"] != "paused"


@pytest.mark.loopback
def test_the_message_box_is_refused_for_a_disabled_supervisor_though_the_overview_reads() -> None:
    module = teams()
    mess = Messenger()
    refused = type("Refused", (Exception,), {"code": "principal_disabled"})()

    def guard() -> None:
        raise refused

    b = module.TeamsBackend(
        {"dev": lambda: fixture()}, messengers={"dev": mess}, guards={"dev": guard}
    )
    body = {"team": "dev", "to": {"pool": "dev"}, "text": "hello", "client_key": "dash-1"}
    assert call(b, "POST", "/api/team-message", body) == (409, {"code": "team_paused"})
    assert mess.sent == []


def test_a_non_loopback_bind_is_refused() -> None:
    module = teams()
    for bind in ("0.0.0.0", "192.168.1.5", "", "::"):
        with pytest.raises(module.DashboardError):
            module.server(backend(), 0, bind)


def test_the_cli_refuses_a_non_loopback_bind(tmp_path: Path) -> None:
    module = teams()
    one = tmp_path / "a.json"
    one.write_text(json.dumps(fixture()))
    assert module.main(["--fixtures", f"dev={one}", "--bind", "0.0.0.0"]) == 2


def test_the_teams_file_is_validated(tmp_path: Path) -> None:
    module = teams()
    path = tmp_path / "teams.json"
    path.write_text(json.dumps({"teams": [{"name": "dev", "host": "d.json"}]}))
    assert module.read_teams(path) == [("dev", tmp_path / "d.json")]
    bads: list[Any] = [
        {"teams": []},
        {"teams": [{"name": "dev", "host": "d.json", "token": TOKEN}]},
        {"teams": [{"name": "a b", "host": "d.json"}]},
        {"teams": [{"name": "dev", "host": "x"}, {"name": "dev", "host": "y"}]},
    ]
    for bad in bads:
        path.write_text(json.dumps(bad))
        with pytest.raises(module.DashboardError):
            module.read_teams(path)


# The mail view


def eng(kernel: Kernel, who: str = "sup-eng") -> Any:
    """The dashboard's teams backend over the real kernel, reading as `who`."""
    module = teams()
    read = module.base.KernelBackend(Supervisor(kernel, who).request, "eng", "eng-team")
    return module.TeamsBackend({"eng": read.overview}, {"eng": read.mail})


def mail(backend: Any, **query: str) -> tuple[int, Any]:
    return call(backend, "GET", "/api/mail?" + "&".join(f"{k}={v}" for k, v in query.items()))


MARKUP = '<script>alert(1)</script><img src=x onerror=alert(2)> <a href="javascript:x">y</a>'


@pytest.mark.loopback
def test_the_mail_view_serves_full_text_to_the_supervisor(team: tuple[Kernel, str, str]) -> None:
    kernel, _, _ = team
    plant(
        kernel,
        "00000000-0000-0000-0000-000000000009",
        "eng-team.dev.0",
        "instance",
        "eng-team.lead.0",
        "2026-11-22T11:00:00+00:00",
        MARKUP,
        {"collection": "work", "record_id": "rec-a"},
    )
    status, page = mail(eng(kernel), team="eng")
    assert status == 200 and page["total"] == 2
    # The text arrives exactly as sent: it is escaped by the page, which only uses textContent.
    assert page["items"][0]["parts"] == [{"text": MARKUP}]
    assert page["items"][1]["parts"] == [{"text": "Item a is ready."}]
    assert "ck-secret" not in json.dumps(page) and "client_key" not in json.dumps(page)


@pytest.mark.loopback
def test_the_mail_view_is_refused_to_anyone_but_the_groups_supervisor(
    team: tuple[Kernel, str, str],
) -> None:
    kernel, _, _ = team
    for who in ("sup-desk", "runtime"):
        status, body = mail(eng(kernel, who), team="eng")
        assert (status, body) == (404, {"code": "group_not_found"})
    # Authority is checked live: a supervisor whose grant lapsed since the page opened is refused.
    backend = eng(kernel)
    assert mail(backend, team="eng")[0] == 200
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM policies WHERE principal_id='sup-eng'")
    assert mail(backend, team="eng") == (403, {"code": "authority_denied"})


@pytest.mark.loopback
def test_a_paused_team_is_still_readable_by_its_supervisor(team: tuple[Kernel, str, str]) -> None:
    kernel, _, _ = team
    backend = eng(kernel)
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE principals SET disabled=1 WHERE principal_id='sup-eng'")
    assert mail(backend, team="eng")[0] == 200
    status, body = call(backend, "GET", "/api/status")
    found = body["teams"][0]
    assert status == 200 and "error" not in found and found["view"]["group"] == "eng-team"
    # Others stay refused, and so does a write by the disabled supervisor.
    for who in ("sup-desk", "runtime"):
        assert mail(eng(kernel, who), team="eng") == (404, {"code": "group_not_found"})
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM policies WHERE principal_id='sup-eng'")
    assert mail(backend, team="eng") == (403, {"code": "authority_denied"})


def paused_backend(**extra: Any) -> Any:
    record = {"paused_at": "2026-11-23T14:05:00+00:00", "reason": "budget review", **extra}
    view = fixture()
    for pool in view["pools"]:
        for member in pool["members"]:
            member["disabled"] = True
    return teams().TeamsBackend({"dev": lambda: view}, pauses={"dev": lambda: record})


@pytest.mark.loopback
def test_a_paused_team_carries_its_pause_since_and_reason() -> None:
    _, body = call(paused_backend(), "GET", "/api/status")
    found = body["teams"][0]
    assert found["state"] == "paused" and "view" in found
    assert found["pause"] == {"since": "2026-11-23T14:05:00+00:00", "reason": "budget review"}
    _, body = call(paused_backend(reason=None), "GET", "/api/status")
    assert body["teams"][0]["pause"]["reason"] is None
    _, body = call(paused_backend(reason="principal_disabled"), "GET", "/api/status")
    assert body["teams"][0]["pause"]["reason"] == "The team has been paused by the owner."
    assert "host" not in json.dumps(body) and TOKEN not in json.dumps(body)


@pytest.mark.loopback
def test_a_kernel_that_refuses_a_paused_team_still_shows_it_paused() -> None:
    refused = type("Refused", (Exception,), {"code": "principal_disabled"})()
    backend = teams().TeamsBackend({"dev": raising(refused)})
    _, body = call(backend, "GET", "/api/status")
    found = body["teams"][0]
    assert found.pop("health")["level"] == "paused"  # additive: the rest is as it was
    assert found == {
        "name": "dev",
        "state": "paused",
        "paused": True,
        "controls": False,
        "pause": {"since": None, "reason": "The team has been paused by the owner."},
    }


def test_the_page_has_the_paused_states_and_phone_layout() -> None:
    script = (KIT / "dashboard_teams.js").read_text()
    page = (KIT / "dashboard_teams.html").read_text()
    for text in (
        "Paused",
        "Resume team",
        "Nothing is being processed; what you see is the last known state.",
        "Paused. Claims can't be released until the team resumes.",
        "Team paused. Messages cannot be sent until the team is resumed.",
        "We could not load this team. Try again in a moment.",
        "Try again",
        "No messages.",
        "Cannot reach the dashboard.",
    ):
        assert text in script
    assert "Checking team status…" in page and 'role="status"' in page
    assert (
        'setAttribute("role", "status")' in script
        and 'el("time"' in (KIT / "dashboard_common.js").read_text()
    )
    assert "innerHTML" not in script and "Cannot read this team's" not in script
    both = page + CSS
    assert "min-height: 44px" in both and ":focus-visible" in both and "padding: 16px" in both


@pytest.mark.loopback
def test_the_mail_view_pages_and_filters(team: tuple[Kernel, str, str]) -> None:
    kernel, _, _ = team
    second = "00000000-0000-0000-0000-000000000009"
    plant(
        kernel,
        second,
        "eng-team.dev.0",
        "instance",
        "eng-team.lead.0",
        "2026-11-22T11:00:00+00:00",
        "Done.",
        {"collection": "work", "record_id": "rec-a"},
    )
    backend = eng(kernel)
    first = mail(backend, team="eng", limit="1")[1]
    assert [m["message_id"] for m in first["items"]] == [second] and first["next"] == second
    rest = mail(backend, team="eng", limit="1", after=first["next"])[1]
    assert [m["parts"] for m in rest["items"]] == [[{"text": "Item a is ready."}]]
    assert rest["next"] is None
    by_member = mail(backend, team="eng", member="eng-team.dev.0")[1]
    assert [m["message_id"] for m in by_member["items"]] == [second]
    by_item = mail(backend, team="eng", item="work/rec-a")[1]
    assert by_item["total"] == 1 and mail(backend, team="eng", item="work/rec-bb")[1]["items"] == []


@pytest.mark.loopback
def test_the_mail_query_is_validated_and_the_team_must_exist(
    team: tuple[Kernel, str, str],
) -> None:
    kernel, _, _ = team
    backend = eng(kernel)
    bad = ["team=eng&limit=0", "team=eng&limit=51", "team=eng&limit=x", "team=eng&item=a%20b",
           "team=eng&member=%3Cb%3E", "team=eng&after=nope", "team=eng&extra=1", "team=eng&team=x",
           "team=eng&%"]  # fmt: skip
    for query in bad:
        status, body = call(backend, "GET", f"/api/mail?{query}")
        assert (status, body) == (400, {"code": "invalid_query"}), query
    assert call(backend, "GET", "/api/mail?team=nope") == (404, {"code": "unknown_team"})
    assert call(backend, "GET", "/api/mail") == (404, {"code": "unknown_team"})
    assert call(backend, "POST", "/api/mail", {})[0] == 404
    assert call(backend, "GET", "/api/mail?team=eng", headers={"Host": "evil.example"})[0] == 403


@pytest.mark.loopback
def test_each_team_reports_its_state() -> None:
    base = teams().base
    view = fixture()
    assert base.team_state(view) in {"running", "stalled", "idle"}

    def members(v: dict[str, Any]) -> list[dict[str, Any]]:
        return [m for pool in v["pools"] for m in pool["members"]]

    running = json.loads(json.dumps(view))
    members(running)[0]["active_task_id"] = "task-1"
    assert base.team_state(running) == "running"
    stalled = json.loads(json.dumps(view))
    for m in members(stalled):
        m["active_task_id"] = None
    stalled["mailbox"]["addresses"] = [{"address": "x", "pending": 2, "in_flight": 0, "dead": 0}]
    assert base.team_state(stalled) == "stalled"
    idle = json.loads(json.dumps(stalled))
    idle["mailbox"]["addresses"] = []
    for m in members(idle):
        m["claims"] = []
    assert base.team_state(idle) == "idle"
    for m in members(running):
        m["disabled"] = True
    assert base.team_state(running) == "paused"
    inactive = json.loads(json.dumps(view))
    inactive["state"] = "deleting"
    assert base.team_state(inactive) == "paused"
    states = {t["name"]: t["state"] for t in call(backend(), "GET", "/api/status")[1]["teams"]}
    assert set(states) == {"dev", "aerarium"} and "paused" not in states.values()
    assert (
        "state"
        not in call(backend(aerarium=raising(OSError())), "GET", "/api/status")[1]["teams"][1]
    )


def test_the_page_renders_mail_as_text_and_fits_a_phone() -> None:
    script = (KIT / "dashboard_teams.js").read_text()
    # The one allowed link: a same-origin /member path with URL-encoded query values.
    script = script.replace(
        "see.href = `/member?${new URLSearchParams({ team: team.name, member: person.id })}`;", ""
    )
    common = (KIT / "dashboard_common.js").read_text()
    page = (KIT / "dashboard_teams.html").read_text()
    body = page.replace("<style>", "", 1).split("</style>")[1]
    # Nothing from the API can become markup or a link: no `href` anywhere in the scripts.
    for unsafe in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "href",
    ):
        assert (
            unsafe not in script
            and unsafe not in common
            and unsafe not in body.split("</nav>")[1].replace('href="/needs"', "")
        )
    assert "createElement" in common and "textContent" in common
    assert 'name="viewport" content="width=device-width, initial-scale=1"' in page
    assert "@media (max-width: 600px)" in page and "overflow-x: auto" in page
    assert "pre-wrap" in (page + CSS) and "overflow-wrap: anywhere" in (page + CSS)
    # The teams are cards that show their health; the server sends the policy against inline script.
    assert "aria-current" in script and "levelOf(team)" in script and "team.health" in script


def test_the_page_shows_work_as_counts_and_what_is_in_flight() -> None:
    script = (KIT / "dashboard_teams.js").read_text()
    for text in (
        "Waiting on ${item.waiting_name}",
        "no change for",
        "In flight",
        "Show ",
    ):
        assert text in script
    assert "Null" not in script and "by_state" not in script  # the server decides what is a column
    for stat in ("Open", "In progress", "In review", "Done"):
        assert stat in (KIT / "dashboard_derive.py").read_text()


def test_waiting_ages_read_as_minutes_hours_and_days() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (KIT / "dashboard_common.js").read_text()
    start = script.index("function waitAge")
    code = script[start : script.index("\n}\n", start) + 3]
    probe = code + "".join(
        f"console.log(waitAge({m} * 60000));" for m in (0, 40, 59, 60, 61, 190, 1439, 1440, 3300)
    )
    out = subprocess.run([node, "-e", probe], capture_output=True, text=True, check=True)
    assert out.stdout.split("\n")[:-1] == [
        "under 1 min",
        "40 min",
        "59 min",
        "1 h",
        "1 h 1 min",
        "3 h 10 min",
        "23 h 59 min",
        "1 d",
        "2 d 7 h",
    ]


def test_relative_times_read_plainly_and_never_as_iso() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (KIT / "dashboard_common.js").read_text()
    start = script.index("function ago")
    code = script[start : script.index("\n}\n", start) + 3]
    now = "Date.parse('2026-12-09T12:00:00Z')"
    stamps = (
        "2026-12-09T11:59:40Z",
        "2026-12-09T11:55:00.123456+00:00",
        "2026-12-09T09:30:00Z",
        "2026-12-06T12:00:00Z",
        "nope",
    )
    probe = code + "".join(f"console.log(ago('{t}', {now}));" for t in stamps)
    out = subprocess.run([node, "-e", probe], capture_output=True, text=True, check=True)
    assert out.stdout.split("\n")[:-1] == ["just now", "5 min ago", "2 h ago", "3 d ago", ""]


# The member page


def kernel_backend(kernel: Kernel, who: str = "sup-eng") -> Any:
    return teams().base.KernelBackend(Supervisor(kernel, who).request, "eng", "eng-team")


def test_the_member_page_reads_card_grants_memory_and_runs(team: tuple[Kernel, str, str]) -> None:
    kernel, _, _ = team
    found = kernel_backend(kernel).member_detail("eng-team.dev.0")
    assert found["member"] == "eng-team.dev.0" and found["pool"] == "dev"
    assert found["active_task_id"] is not None and found["claims"] == ["work/rec-a"]
    assert found["memory"]["version"] is None and found["memory"]["limit_bytes"] == 1048576
    assert [r["member"] for r in found["runs"]] == ["eng-team.dev.0"]
    assert found["runs_next"] is None
    module = teams()
    backend_ = module.base.KernelBackend(Supervisor(kernel, "sup-eng").request, "eng", "eng-team")
    with pytest.raises(module.base.DashboardError) as stranger:
        backend_.member_detail("eng-team.dev.9")
    assert stranger.value.code == "member_not_found"


def test_the_member_page_is_refused_to_anyone_but_the_groups_supervisor(
    team: tuple[Kernel, str, str],
) -> None:
    kernel, _, _ = team
    for who in ("sup-desk", "runtime"):
        with pytest.raises(ClientError) as refused:
            kernel_backend(kernel, who).member_detail("eng-team.dev.0")
        assert refused.value.code == "group_not_found"
    task = kernel_backend(kernel).member_detail("eng-team.dev.0")["active_task_id"]
    with pytest.raises(ClientError) as stranger:
        kernel_backend(kernel, "sup-desk").calls(task, "", 10)
    assert stranger.value.code == "group_not_found"


def test_the_member_queries_are_checked() -> None:
    base = teams().base
    assert base.detail_query("team=eng&member=eng-team.dev.0")["limit"] == 20
    assert base.detail_query("team=eng&task=task-1&after=call-0003&limit=5")["limit"] == 5
    bads = ("x=1", "team=a b", "member=%3Cb%3E", "limit=0", "limit=51", "team=a&team=b", "task=/e")
    for bad in bads:
        with pytest.raises(base.DashboardError):
            base.detail_query(bad)


def test_the_member_page_has_no_route_to_markup_or_a_credential() -> None:
    page = (KIT / "dashboard_member.html").read_text()
    script = (KIT / "dashboard_member.js").read_text()
    assert '<script src="/dashboard_member.js">' in page and "<form" not in page
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "authorization" not in script.lower() and "bearer" not in script.lower()
    assert "method:" not in script  # every request is a GET
    paths = set(re.findall(r"get\(`(/api/[a-z]+)", script))
    assert paths == {"/api/member", "/api/calls", "/api/mail"}


@pytest.mark.loopback
def test_the_member_page_is_served_and_its_data_comes_from_the_teams_reader() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def read(kind: str, query: dict[str, Any]) -> dict[str, Any]:
        seen.append((kind, query))
        return {"kind": kind}

    module = teams()
    b = module.TeamsBackend({"dev": lambda: fixture()}, details={"dev": read})
    status, page = call(b, "GET", "/member?team=dev&member=dev-team.dev.1")
    assert status == 200 and "dashboard_member.js" in page
    assert call(b, "GET", "/dashboard_member.js")[0] == 200
    member = "/api/member?team=dev&member=dev-team.dev.1"
    assert call(b, "GET", member) == (200, {"kind": "member"})
    assert call(b, "GET", "/api/calls?team=dev&task=task-1&limit=5") == (200, {"kind": "calls"})
    assert seen[1][1] == {"team": "dev", "task": "task-1", "limit": 5}
    assert call(b, "GET", "/api/member?team=nope&member=a")[0] == 404
    assert call(b, "GET", "/api/member?team=dev&member=%3Cb%3E")[0] == 400
    evil = {"Host": "evil.example"}
    assert call(b, "GET", "/api/member?team=dev&member=a", headers=evil)[0] == 403
    bare = call(backend(), "GET", "/api/member?team=dev&member=a")
    assert bare == (404, {"code": "detail_unavailable"})
    for method in ("POST", "PUT", "DELETE"):
        assert call(b, method, "/api/member?team=dev&member=a", {})[0] in (404, 501)


@pytest.mark.loopback
def test_a_stuck_claim_is_released_through_the_teams_reader() -> None:
    seen: list[tuple[str, str, str]] = []

    def release(collection: str, record_id: str, reason: str) -> dict[str, Any]:
        seen.append((collection, record_id, reason))
        return {"released": True}

    record = "rec-" + "a" * 32
    module = teams()
    web = module.TeamsBackend({"dev": lambda: fixture()}, releases={"dev": release})
    body = {"team": "dev", "collection": "work", "record_id": record, "reason": " stuck "}
    assert call(web, "POST", "/api/release", body) == (200, {"released": True})
    assert seen == [("work", record, "stuck")]
    for bad in (
        {**body, "record_id": record + "/../x"},
        {**body, "collection": "work/../x"},
        {**body, "record_id": record + "\n"},
        {**body, "record_id": "../x"},
        {**body, "collection": "A b"},
        {**body, "reason": "  "},
        {**body, "reason": "x" * 501},
        {**body, "extra": 1},
        {"team": "dev"},
    ):
        assert call(web, "POST", "/api/release", bad)[0] == 400
    assert call(web, "POST", "/api/release", {**body, "team": "nope"})[0] == 404
    assert len(seen) == 1
    # Without a reader for the team, nothing is sent.
    bare = module.TeamsBackend({"dev": lambda: fixture()})
    assert call(bare, "POST", "/api/release", body)[0] == 404
    assert len(seen) == 1


@pytest.mark.loopback
def test_a_member_is_woken_through_the_teams_reader_with_one_key() -> None:
    seen: list[tuple[str, str]] = []

    def wake(member: str, key: str) -> dict[str, Any]:
        seen.append((member, key))
        return {"receipt": "r-1"}

    module = teams()
    web = module.TeamsBackend({"dev": lambda: fixture()}, wakers={"dev": wake})
    body = {"team": "dev", "member": "dev.worker.0", "client_key": "wk-1"}
    assert call(web, "POST", "/api/wake", body) == (200, {"receipt": "r-1"})
    assert seen == [("dev.worker.0", "wk-1")]
    for bad in (
        {**body, "member": "../x"},
        {**body, "client_key": ""},
        {**body, "extra": 1},
        {"team": "dev"},
    ):
        assert call(web, "POST", "/api/wake", bad)[0] == 400
    assert call(web, "POST", "/api/wake", {**body, "team": "nope"})[0] == 404
    bare = module.TeamsBackend({"dev": lambda: fixture()})
    assert call(bare, "POST", "/api/wake", body)[0] == 404
    assert len(seen) == 1


def test_the_teams_page_counts_what_needs_the_owner_from_the_servers_derivation() -> None:
    script = (KIT / "dashboard_teams.js").read_text()
    for text in ("needsText", "Open Needs you", "nav-needs", "needs.total"):
        assert text in script
    # The fixture the screenshots render carries unanswered mail and a stuck claim.
    fixture = json.loads((KIT / "dashboard.fixture.json").read_text())
    assert fixture["supervisor_mail"]["unanswered"] == 1
    assert fixture["collections"][0]["claimed"][0]["updated_at"]


def test_member_refresh_keeps_open_panels_and_focus() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (KIT / "dashboard_member.js").read_text()
    start = script.index("function keepOpen")
    code = script[start : script.index("\n}\n", start) + 3]
    probe = (
        """
const box = (key, open) => ({ tagName: "DETAILS", dataset: { key }, open, summary: null,
  querySelector() { return this.summary; } });
const make = (keys, openKeys) => keys.map((k) => { const d = box(k, openKeys.includes(k));
  d.summary = { tagName: "SUMMARY", dataset: {}, parentElement: d,
    focus() { global.focused = k; } };
  return d; });
let items = make(["a", "b", "c"], ["b"]);
const root = { contains: (n) => n === document.activeElement || items.some((d) => d.summary === n),
  querySelectorAll(sel) { return sel === "details[open]" ? items.filter((d) => d.open) : items; } };
global.window = { scrollX: 0, scrollY: 120, scrollTo(x, y) { global.scrolled = [x, y]; } };
global.document = { activeElement: items[1].summary };
"""
        + code
        + """
keepOpen([root], () => { items = make(["new", "a", "b", "c"], []); });
console.log(items.map((d) => d.open).join(","), global.focused, global.scrolled.join(","));
"""
    )
    out = subprocess.run([node, "-e", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "false,false,true,false b 0,120"


@pytest.mark.loopback
def test_needs_you_lists_what_waits_on_the_owner_and_records_a_decision() -> None:
    module = teams()
    b = module.fixture_backend([("dev", KIT / "dashboard.fixture.gen-busy.json")])
    status, found = call(b, "GET", "/api/needs")
    assert status == 200 and found["count"] == 3
    team = found["teams"][0]
    assert len(team["questions"]) == 1 and len(team["updates"]) == 2
    dead = {"team": "dev", "delivery_id": team["dead_mail"][0]["delivery_id"], "action": "retry"}
    # The kernel's integer id goes back as listed; a string or a bool is not an id.
    assert type(dead["delivery_id"]) is int
    for wrong in (str(dead["delivery_id"]), True, 0, -1):
        assert call(b, "POST", "/api/dead-mail", {**dead, "delivery_id": wrong})[0] == 400
    assert call(b, "POST", "/api/dead-mail", dead)[0] == 200
    assert call(b, "POST", "/api/dead-mail", dead)[0] == 409
    assert call(b, "POST", "/api/dead-mail", {**dead, "action": "x"})[0] == 400
    assert call(b, "GET", "/api/needs")[1]["teams"][0]["dead_mail"] == []
    first = found["teams"][0]["items"][0]
    assert first["needed"] == "Approve mock v1: member page redesign"
    body = {"team": "dev", "record_id": first["record_id"], "decision": "approve", "comment": ""}
    status, done = call(b, "POST", "/api/decide", body)
    assert status == 200 and done["recorded_as"].startswith("Mock approved: rec-31bf")
    assert call(b, "GET", "/api/needs")[1]["count"] == 2
    assert call(b, "POST", "/api/decide", body)[0] == 409
    ask = found["teams"][0]["items"][1]["record_id"]
    empty = {"team": "dev", "record_id": ask, "decision": "answer", "comment": " "}
    assert call(b, "POST", "/api/decide", empty)[1] == {"code": "comment_required"}
    assert call(b, "POST", "/api/decide", {**empty, "team": "nope"})[0] == 404
    assert call(b, "POST", "/api/decide", {"team": "dev"})[1] == {"code": "invalid_decision"}
    assert call(b, "GET", "/needs")[0] == 200
    page = (KIT / "dashboard_needs.js").read_text()
    assert "innerHTML" not in page
    # An approval is an item with a version, whatever the team's label for it.
    assert "item.kind" not in page and "item.mock_version !== null" in page


@pytest.mark.loopback
def test_the_board_page_reads_and_writes_through_the_kernel_view() -> None:
    module = teams()
    pairs = [("dev", KIT / "dashboard.fixture.gen-busy.json")]
    pairs += [("docs", KIT / "dashboard.fixture.gen-quiet.json")]
    pairs += [("desk", KIT / "dashboard.fixture.gen-desk.json")]
    b = module.fixture_backend(pairs)
    status, found = call(b, "GET", "/api/board")
    assert status == 200
    assert {t["team"]: t["enabled"] for t in found["teams"]} == {
        "dev": True,
        "docs": True,
        "desk": False,
    }
    assert call(b, "GET", "/api/board?team=desk")[1] == {"code": "board_disabled"}
    status, over = call(b, "GET", "/api/board?team=dev")
    assert status == 200 and over["new"] > 0
    first = next(c for c in over["channels"] if c["name"] == "general")
    assert first["new"] >= 1
    status, listed = call(b, "GET", "/api/board?team=dev&view=posts&channel=general")
    assert [p["title"] for p in listed["posts"]][-1] == "House rules for the board"
    status, thread = call(b, "GET", "/api/board?team=dev&view=thread&post_id=4")
    assert status == 200 and len(thread["replies"]) == 2
    assert call(b, "GET", "/api/board?team=dev&view=posts")[1] == {"code": "invalid_query"}
    assert call(b, "GET", "/api/board?team=dev&view=posts&channel=nope")[0] == 404
    status, found = call(b, "GET", "/api/board?team=dev&view=search&query=cache")
    assert [p["post_id"] for p in found["posts"]] == [5]
    # Posting: the author is set by the backend, never by the caller.
    post = {
        "team": "dev",
        "action": "post",
        "channel": "general",
        "title": "Hi",
        "body": "From the owner",
        "client_key": "k1",
    }
    status, made = call(b, "POST", "/api/board", post)
    assert status == 200 and made["post"]["author"] == "owner" and made["receipt_id"]
    assert call(b, "POST", "/api/board", post)[1]["post"]["post_id"] == made["post"]["post_id"]
    assert call(b, "POST", "/api/board", {**post, "author": "x"})[1] == {
        "code": "invalid_board_request"
    }
    reply = {"team": "dev", "action": "reply", "post_id": 4, "body": "ok", "client_key": "k2"}
    assert call(b, "POST", "/api/board", reply)[1]["post"]["parent_id"] == 4
    pin = {"team": "dev", "action": "pin", "post_id": 4, "pinned": True}
    assert call(b, "POST", "/api/board", pin)[1]["post"]["pinned_by"] == "owner"
    assert call(b, "POST", "/api/board", {"team": "dev", "action": "read"})[0] == 200
    assert call(b, "GET", "/api/board?team=dev")[1]["new"] == 0
    assert call(b, "POST", "/api/board", {**post, "team": "desk"})[1] == {"code": "board_disabled"}
    assert call(b, "POST", "/api/board", {**post, "team": "zzz"})[0] == 404


@pytest.mark.loopback
def test_the_board_page_and_its_nav_entry_exist_only_when_a_board_is_on() -> None:
    module = teams()
    on = module.fixture_backend([("dev", KIT / "dashboard.fixture.gen-busy.json")])
    status, page = call(on, "GET", "/")
    assert status == 200 and '<a href="/board">Board</a>' in page
    assert call(on, "GET", "/board")[0] == 200
    off = module.fixture_backend([("desk", KIT / "dashboard.fixture.gen-desk.json")])
    status, page = call(off, "GET", "/")
    assert status == 200 and "/board" not in page and "board-nav" not in page
    assert call(off, "GET", "/board")[0] == 404
    script = (KIT / "dashboard_board.js").read_text()
    assert "innerHTML" not in script and "author:" not in script


def test_a_failed_member_card_offers_wake_and_a_real_link() -> None:
    script = (KIT / "dashboard_teams.js").read_text()
    assert "No retry is scheduled." in script
    assert 'el("a", "See what happened")' in script
    assert "see.href =" in script
    assert "Team is paused; resume it first" in script
    assert "Wake requested" in script
    css = (KIT / "dashboard.css").read_text()
    assert ".see-link" in css and "min-height: 44px" in css


def test_back_to_teams_is_hidden_unless_a_team_is_open_on_a_phone() -> None:
    css = CSS
    # button.link sets display:inline, so the hiding rule must out-rank it
    assert "button.back-link { display: none;" in css
    assert "body.detail button.back-link:not([hidden]) { display: inline-flex; }" in css
    phone = css.split("@media (max-width: 899px) {")[-1]
    assert "body.detail button.back-link" in phone
