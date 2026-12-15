"""OIDC authorization-code login for the dashboard (SSO beside token login).

Host file (`--oidc FILE`), JSON:
    {"issuer": "https://sso.example.com", "client_id": "cardea",
     "authorization_endpoint": "https://sso.example.com/authorize",
     "token_endpoint": "https://sso.example.com/token",
     "redirect_uri": "http://127.0.0.1:8765/api/oidc/callback",
     "client_secret_file": "/etc/cardea/oidc.secret", "claim": "email"}

The client secret is read from its own file, used only in the token request and never shown. The
id token arrives from the token endpoint over TLS, so it is checked for issuer, audience, expiry
and nonce (OIDC Core 3.1.3.7); the code is bound to this login by `state` and PKCE. The verified
claim must name a user of the users file (`"oidc": "<claim value>"`); anyone else is refused.
"""

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

PENDING_SECONDS = 600
SKEW_SECONDS = 60
KEYS = {
    "issuer",
    "client_id",
    "authorization_endpoint",
    "token_endpoint",
    "redirect_uri",
    "client_secret_file",
    "claim",
}


class OidcError(Exception):
    def __init__(self, code: str, status: int = 401) -> None:
        super().__init__(code)
        self.code, self.status = code, status


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def loopback(parts: Any) -> bool:
    return parts.hostname in ("127.0.0.1", "localhost", "::1")


def http_exchange(url: str, form: dict[str, str]) -> dict[str, Any]:
    request = Request(url, urlencode(form).encode(), {"Accept": "application/json"})  # noqa: S310
    try:
        with urlopen(request, timeout=10) as response:  # noqa: S310
            found = json.loads(response.read(1_000_000))
    except (OSError, ValueError):
        raise OidcError("oidc_issuer_unavailable", 502) from None
    return found if isinstance(found, dict) else {}


class Oidc:
    def __init__(
        self,
        config: object,
        secret: str,
        exchange: Callable[[str, dict[str, str]], dict[str, Any]] = http_exchange,
        clock: Callable[[], float] = time.time,
    ) -> None:
        optional = {"claim", "client_secret_file"}
        ok = isinstance(config, dict) and KEYS - optional <= set(config) <= KEYS
        if not ok or not secret:
            raise OidcError("invalid_oidc", 400)
        conf: dict[str, str] = {str(k): v for k, v in cast(dict[str, str], config).items()}
        if not all(isinstance(v, str) and v for v in conf.values()):
            raise OidcError("invalid_oidc", 400)
        if urlsplit(conf["redirect_uri"]).scheme not in ("https", "http"):
            raise OidcError("invalid_oidc", 400)
        for key in ("issuer", "authorization_endpoint", "token_endpoint"):
            parts = urlsplit(conf[key])  # the id token is trusted for the TLS it came over
            if parts.scheme != "https" and not (parts.scheme == "http" and loopback(parts)):
                raise OidcError("invalid_oidc", 400)
        self.conf = conf
        self.claim = conf.get("claim", "email")
        self.secret, self.exchange, self.clock = secret, exchange, clock
        self.pending: dict[str, tuple[str, str, float]] = {}

    @classmethod
    def load(cls, path: Path) -> "Oidc":
        try:
            config = json.loads(path.read_text())
            secret = Path(config["client_secret_file"]).read_text().strip()
        except (OSError, ValueError, KeyError, TypeError):
            raise OidcError("invalid_oidc", 400) from None
        return cls(config, secret)

    def start(self) -> tuple[str, str]:
        """The issuer URL and the state, which the caller binds to the browser (a cookie)."""
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        state, nonce, verifier = (secrets.token_urlsafe(24) for _ in range(3))
        self.pending[state] = (nonce, verifier, now + PENDING_SECONDS)
        challenge = b64(hashlib.sha256(verifier.encode()).digest())
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.conf["client_id"],
                "redirect_uri": self.conf["redirect_uri"],
                "scope": "openid email",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{self.conf['authorization_endpoint']}?{query}", state

    def verified_claim(self, query: dict[str, str], browser: str | None) -> str:
        """The claim value of a valid login, or an OidcError naming why it was refused.

        `browser` is the state the starting browser holds (cookie): a callback from any other
        browser is refused, so a login someone else started cannot be handed to a victim."""
        now = self.clock()
        if not browser or not secrets.compare_digest(browser, query.get("state", "")):
            self.pending.pop(query.get("state", ""), None)
            raise OidcError("oidc_state")
        entry = self.pending.pop(query.get("state", ""), None)
        if entry is None or entry[2] <= now or not query.get("code"):
            raise OidcError("oidc_state")
        nonce, verifier, _ = entry
        found = self.exchange(
            self.conf["token_endpoint"],
            {
                "grant_type": "authorization_code",
                "code": query["code"],
                "redirect_uri": self.conf["redirect_uri"],
                "client_id": self.conf["client_id"],
                "client_secret": self.secret,
                "code_verifier": verifier,
            },
        )
        claims = self.claims(found.get("id_token"))
        if claims.get("iss") != self.conf["issuer"]:
            raise OidcError("oidc_issuer")
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if self.conf["client_id"] not in audiences:
            raise OidcError("oidc_audience")
        if len(audiences) > 1 and claims.get("azp") != self.conf["client_id"]:
            raise OidcError("oidc_audience")
        expires = claims.get("exp")
        if not isinstance(expires, int | float) or expires + SKEW_SECONDS <= now:
            raise OidcError("oidc_expired")
        if claims.get("nonce") != nonce:
            raise OidcError("oidc_state")
        value = claims.get(self.claim)
        if not isinstance(value, str) or not value or claims.get("email_verified") is False:
            raise OidcError("oidc_unmapped_user", 403)
        return value

    @staticmethod
    def claims(token: object) -> dict[str, Any]:
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 3:
            raise OidcError("oidc_token_invalid")
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        except ValueError:
            raise OidcError("oidc_token_invalid") from None
        if not isinstance(payload, dict):
            raise OidcError("oidc_token_invalid")
        return payload
