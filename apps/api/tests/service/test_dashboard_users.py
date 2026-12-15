"""Named dashboard users (deploy/team-kit/dashboard.py `Users`): token login, owner and viewer
roles enforced in code on every mutating route, the acting user named in the text, no secret
shown."""

import hashlib
from typing import Any

import pytest
from test_dashboard import dashboard
from test_dashboard_teams import backend, teams

__all__ = []

TOKENS = {"ann": "ann-token-1", "bob": "bob-token-2"}


def users() -> Any:
    def digest(t: str) -> str:
        return hashlib.sha256(t.encode()).hexdigest()

    return dashboard().Users(
        [
            {"name": "ann", "role": "owner", "token_hash": digest(TOKENS["ann"])},
            {"name": "bob", "role": "viewer", "token_hash": digest(TOKENS["bob"])},
        ]
    )


def as_user(known: Any, name: str | None, method: str, path: str, body: Any = None) -> Any:
    headers = {}
    if name:
        found = known.login(TOKENS[name])
        headers["Cookie"] = f"cardea_session={found[0]}"
    build = lambda b, p: teams().server(b, p, users=known)  # noqa: E731
    from test_dashboard import call as raw

    return raw(backend(), method, path, body, headers, build=build)


@pytest.mark.loopback
def test_no_login_no_data() -> None:
    known = users()
    assert as_user(known, None, "GET", "/api/status")[1] == {"code": "login_required"}
    assert as_user(known, None, "POST", "/api/message", {})[0] == 401


@pytest.mark.loopback
@pytest.mark.parametrize(
    "path",
    [
        "/api/control",
        "/api/release",
        "/api/wake",
        "/api/decide",
        "/api/dead-mail",
        "/api/board",
        "/api/team-message",
        "/api/settings/apply",
        "/api/settings/preview",
    ],
)
def test_viewer_is_refused_every_write_with_a_reason(path: str) -> None:
    status, found = as_user(users(), "bob", "POST", path, {})
    assert status == 403 and found["code"] == "viewer_read_only" and found["reason"]


@pytest.mark.loopback
def test_viewer_reads_and_owner_passes_the_role_check() -> None:
    known = users()
    assert as_user(known, "bob", "GET", "/api/status")[0] == 200
    assert as_user(known, "bob", "GET", "/api/whoami")[1] == {"name": "bob", "role": "viewer"}
    # the owner reaches the route itself (it then refuses the empty body, not the role)
    status, found = as_user(known, "ann", "POST", "/api/decide", {})
    assert status != 403 and found["code"] != "viewer_read_only"


@pytest.mark.loopback
def test_login_unknown_token_and_cookie_flags_and_no_secret() -> None:
    known = users()
    assert as_user(known, None, "POST", "/api/login", {"token": "nope"})[0] == 401
    status, found = as_user(known, None, "POST", "/api/login", {"token": TOKENS["ann"]})
    assert status == 200 and found == {"name": "ann", "role": "owner"}
    assert "token" not in str(found) and "hash" not in str(found)


@pytest.mark.loopback
def test_the_acting_user_is_named_in_the_text() -> None:
    sent: list[str] = []
    module = teams()
    known = users()
    found = known.login(TOKENS["ann"])
    base = backend()

    def record(body: Any) -> dict[str, bool]:
        sent.append(body["text"])
        return {"ok": True}

    base.team_message = record
    from test_dashboard import call as raw

    body = {"team": "dev", "to": {"pool": "dev"}, "text": "hi", "client_key": "k1"}
    status, _ = raw(
        base,
        "POST",
        "/api/team-message",
        body,
        {"Cookie": f"cardea_session={found[0]}"},
        build=lambda b, p: module.server(b, p, users=known),
    )
    assert status == 201 and sent == ["[ann] hi"]


def test_users_file_is_validated() -> None:
    mod = dashboard()
    good = {"name": "a", "role": "owner", "token_hash": "0" * 64}
    for bad in ([], [{**good, "role": "root"}], [{**good, "token_hash": "x"}], [good, good]):
        with pytest.raises(mod.DashboardError):
            mod.Users(bad)
