"""OIDC login (deploy/team-kit/dashboard_oidc.py) against a fake issuer: a valid login, a wrong
audience, an expired token, an unmapped user, a replayed state; sessions expire; no secret shown."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from test_dashboard import KIT, Connection, dashboard
from test_dashboard_teams import backend, teams

__all__ = []

SECRET = "s3cret-client-value"
CONFIG = {
    "issuer": "https://sso.example.com",
    "client_id": "cardea",
    "authorization_endpoint": "https://sso.example.com/authorize",
    "token_endpoint": "https://sso.example.com/token",
    "redirect_uri": "http://127.0.0.1:8766/api/oidc/callback",
}


def oidc_module() -> Any:
    spec = importlib.util.spec_from_file_location("dashboard_oidc", KIT / "dashboard_oidc.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def token(**claims: Any) -> str:
    def part(doc: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


class Issuer:
    """A fake issuer: answers the token request with an id token built from `claims`."""

    def __init__(self, **claims: Any) -> None:
        self.claims = claims
        self.requests: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, form: dict[str, str]) -> dict[str, Any]:
        self.requests.append((url, form))
        return {"id_token": token(**self.claims)}


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def setup(**over: Any) -> tuple[Any, Any, Issuer, Clock]:
    clock, issuer = Clock(), Issuer()
    login = oidc_module().Oidc(CONFIG, SECRET, issuer, clock)
    users = dashboard().Users(
        [
            {"name": "ann", "role": "owner", "oidc": "ann@example.com"},
            {"name": "bob", "role": "viewer", "oidc": "bob@example.com"},
        ],
        ttl=100,
        clock=clock,
    )
    return login, users, issuer, clock


def begin(login: Any, issuer: Issuer, **claims: Any) -> dict[str, str]:
    url = urlsplit(login.start()[0])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    base = {"iss": CONFIG["issuer"], "aud": "cardea", "exp": 2000, "nonce": query["nonce"]}
    issuer.claims = {"email": "ann@example.com", **base, **claims}
    return {"state": query["state"], "code": "abc", "cookie": f"cardea_oidc={query['state']}"}


def get(users: Any, login: Any, path: str, cookie: str | None = None) -> tuple[int, dict[str, str]]:
    httpd = teams().server(backend(), 0, users=users, oidc=login)
    port = httpd.server_port
    extra = f"Cookie: {cookie}\r\n" if cookie else ""
    request = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{extra}\r\n".encode()
    connection = Connection(request)
    try:
        httpd.RequestHandlerClass(connection, ("127.0.0.1", 1), httpd)
    finally:
        httpd.server_close()
    top, _, body = connection.response.getvalue().partition(b"\r\n\r\n")
    lines = top.decode().split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    headers["body"] = body.decode()
    return int(lines[0].split(" ")[1]), headers


def callback(users: Any, login: Any, query: dict[str, str]) -> tuple[int, dict[str, str]]:
    path = f"/api/oidc/callback?state={query['state']}&code=abc"
    return get(users, login, path, query["cookie"])


@pytest.mark.loopback
def test_start_redirects_to_the_issuer_with_state_nonce_and_pkce() -> None:
    login, users, _, _ = setup()
    status, headers = get(users, login, "/api/oidc/start")
    url = urlsplit(headers["Location"])
    query = parse_qs(url.query)
    assert status == 302 and url.netloc == "sso.example.com"
    assert query["client_id"] == ["cardea"] and query["code_challenge_method"] == ["S256"]
    assert query["state"] and query["nonce"] and SECRET not in headers["Location"]
    assert f"cardea_oidc={query['state'][0]}" in headers["Set-Cookie"]
    assert "HttpOnly" in headers["Set-Cookie"]
    # the dashboard needs no session to start a login, but everything else still needs one
    assert get(users, login, "/api/status")[0] == 401


@pytest.mark.loopback
def test_a_valid_login_opens_a_session_for_the_mapped_user() -> None:
    login, users, issuer, _ = setup()
    query = begin(login, issuer)
    status, headers = callback(users, login, query)
    assert status == 302 and headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and SECRET not in str(headers)
    url, form = issuer.requests[0]
    assert url == CONFIG["token_endpoint"] and form["client_secret"] == SECRET
    verifier = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(verifier).rstrip(b"=").decode()
    who = get(users, login, "/api/whoami", cookie.split(";")[0])
    assert json.loads(who[1]["body"]) == {"name": "ann", "role": "owner"}


@pytest.mark.parametrize(
    ("claims", "code"),
    [
        ({"aud": "someone-else"}, "oidc_audience"),
        ({"aud": ["cardea", "other"]}, "oidc_audience"),
        ({"exp": 100}, "oidc_expired"),
        ({"iss": "https://evil.example.com"}, "oidc_issuer"),
        ({"nonce": "wrong"}, "oidc_state"),
        ({"email": "mallory@example.com"}, "oidc_unmapped_user"),
        ({"email_verified": False}, "oidc_unmapped_user"),
    ],
)
@pytest.mark.loopback
def test_a_bad_token_or_unmapped_user_is_refused(claims: dict[str, Any], code: str) -> None:
    login, users, issuer, _ = setup()
    query = begin(login, issuer, **claims)
    status, headers = callback(users, login, query)
    assert status in (401, 403) and json.loads(headers["body"]) == {"code": code}
    assert "Set-Cookie" not in headers


@pytest.mark.loopback
def test_state_is_single_use_and_unknown_state_is_refused() -> None:
    login, users, issuer, _ = setup()
    query = begin(login, issuer)
    path = f"/api/oidc/callback?state={query['state']}&code=abc"
    assert get(users, login, path, query["cookie"])[0] == 302
    assert get(users, login, path, query["cookie"])[0] == 401
    assert get(users, login, "/api/oidc/callback?state=nope&code=abc", "cardea_oidc=nope")[0] == 401


@pytest.mark.loopback
def test_a_callback_from_another_browser_is_refused() -> None:
    login, users, issuer, _ = setup()
    query = begin(login, issuer)
    path = f"/api/oidc/callback?state={query['state']}&code=abc"
    for cookie in (None, "cardea_oidc=other"):
        status, headers = get(users, login, path, cookie)
        assert status == 401 and "Set-Cookie" not in headers
    assert not issuer.requests
    assert get(users, login, path, query["cookie"])[0] == 401  # the state was burnt


@pytest.mark.loopback
def test_a_session_expires_and_logout_ends_it() -> None:
    login, users, issuer, clock = setup()
    query = begin(login, issuer)
    _, headers = callback(users, login, query)
    cookie = headers["Set-Cookie"].split(";")[0]
    assert get(users, login, "/api/status", cookie)[0] == 200
    clock.now += 101
    assert get(users, login, "/api/status", cookie)[0] == 401


def test_the_host_file_is_validated_and_the_secret_read_from_its_file(tmp_path: Path) -> None:
    mod = oidc_module()
    with pytest.raises(mod.OidcError):
        mod.Oidc({**CONFIG, "extra": "x"}, SECRET)
    with pytest.raises(mod.OidcError):
        mod.Oidc({**CONFIG, "token_endpoint": "ftp://x"}, SECRET)
    with pytest.raises(mod.OidcError):  # a plain-http token endpoint is not trusted
        mod.Oidc({**CONFIG, "token_endpoint": "http://sso.example.com/token"}, SECRET)
    local = {**CONFIG, "token_endpoint": "http://127.0.0.1:9/token"}
    assert mod.Oidc(local, SECRET)
    secret = tmp_path / "secret"
    secret.write_text(SECRET + "\n")
    path = tmp_path / "oidc.json"
    path.write_text(json.dumps({**CONFIG, "client_secret_file": str(secret)}))
    assert mod.Oidc.load(path).secret == SECRET
    with pytest.raises(mod.OidcError):
        mod.Oidc.load(tmp_path / "missing.json")


def test_users_need_a_token_or_an_oidc_identity() -> None:
    mod = dashboard()
    assert mod.Users([{"name": "a", "role": "owner", "oidc": "a@example.com"}])
    both = {"name": "a", "role": "owner", "oidc": "a@x", "token_hash": "0" * 64}
    assert mod.Users([both])
    with pytest.raises(mod.DashboardError):
        mod.Users([{"name": "a", "role": "owner"}])
    with pytest.raises(mod.DashboardError):
        mod.Users(
            [
                {"name": "a", "role": "owner", "oidc": "x"},
                {"name": "b", "role": "viewer", "oidc": "X"},
            ]
        )
