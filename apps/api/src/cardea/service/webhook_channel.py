"""Owner questions and approvals through a signed webhook (Slack works as a target).

Outbound: `WebhookSender` posts one JSON message per owner notice (an item waiting on the
owner, see `owner_notice.py`) to the host's webhook URL, signed with HMAC-SHA256 over
`<timestamp>.<body>`. The payload holds the item id, title, the question and a dashboard
link; never a secret, a credential or an agent's free text beyond what the notice carries.
When the webhook is unreachable or refuses, `FallbackSender` hands the notice to the email
sender; with no email the failure leaves the item due, so it stays on Needs you.

Inbound: `verify` checks a callback's signature (constant time), its timestamp (a replay
window) and its shape. `decide_callback` maps the channel user to a kernel principal from
the host file and records the decision through `approval_requests.record_decision`, so the
principal's own `approve` right is checked like any approval. The decision ID derives from
the callback ID, so a callback is receipted at most once; a second delivery is refused
with `callback_replayed`.
"""

import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from pydantic import JsonValue

from cardea.service import approval_requests
from cardea.service.approval_requests import DecisionRequest
from cardea.service.database import Fault, borrow
from cardea.service.models import now
from cardea.service.owner_notice import Notice, Sender

if TYPE_CHECKING:
    from cardea.service.kernel import Kernel

log = logging.getLogger("cardea.webhook_channel")

SIGNATURE_HEADER = "X-Cardea-Signature"
TIMESTAMP_HEADER = "X-Cardea-Timestamp"
MAX_AGE = timedelta(minutes=5)
MAX_BODY = 16384

Post = Callable[[str, bytes, Mapping[str, str]], int]


@dataclass(frozen=True)
class WebhookConfig:
    """From the host file. `secret` is read from a private file by the caller."""

    url: str
    secret: bytes
    dashboard_url: str
    # Channel user ID -> kernel principal ID. A user not listed cannot decide anything.
    users: Mapping[str, str] = field(default_factory=dict)


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256)
    return "v1=" + mac.hexdigest()


def post_https(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    """POST over HTTPS, no redirects; returns the status."""
    if not url.startswith("https://"):
        raise ValueError("webhook url must be https")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with opener.open(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def payload(config: WebhookConfig, notice: Notice) -> dict[str, JsonValue]:
    """What leaves the host: ids, title, question and a link. No secrets."""
    return {
        "kind": "owner_notice",
        "notice": notice.kind,
        "record_id": notice.record_id,
        "title": notice.title,
        "question": notice.question,
        "waiting_since": notice.waiting_since,
        "link": config.dashboard_url,
        "text": f"Waiting on you: {notice.title} ({notice.record_id}) {config.dashboard_url}",
        "idempotency_key": notice.effect_key,
    }


class WebhookSender:
    """A `owner_notice.Sender` that posts to the webhook; raises when it is not delivered."""

    def __init__(
        self,
        config: WebhookConfig,
        reminder_after: timedelta,
        window: timedelta,
        limit: int,
        post: Post = post_https,
        clock: Callable[[], datetime] = now,
    ) -> None:
        self.config = config
        self.reminder_after = reminder_after
        self.window = window
        self.limit = limit
        self.post = post
        self.clock = clock

    def send(self, notice: Notice) -> None:
        body = json.dumps(payload(self.config, notice), sort_keys=True).encode()
        stamp = str(int(self.clock().timestamp()))
        headers = {
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: stamp,
            SIGNATURE_HEADER: sign(self.config.secret, stamp, body),
        }
        status = self.post(self.config.url, body, headers)
        if not 200 <= status < 300:
            raise ConnectionError(f"webhook status {status}")


class FallbackSender:
    """Webhook first; the email sender when the webhook does not deliver."""

    def __init__(self, primary: WebhookSender, fallback: Sender | None) -> None:
        self.primary = primary
        self.fallback = fallback
        self.reminder_after = primary.reminder_after
        self.window = primary.window
        self.limit = primary.limit

    def send(self, notice: Notice) -> None:
        try:
            self.primary.send(notice)
        except Exception as error:
            log.warning("webhook for %s failed: %s", notice.record_id, type(error).__name__)
            if self.fallback is None:
                raise
            self.fallback.send(notice)


def verify(secret: bytes, headers: Mapping[str, str], body: bytes, at: datetime) -> dict[str, Any]:
    """The callback's JSON when its signature and timestamp hold; a Fault otherwise."""
    lowered = {k.lower(): v for k, v in headers.items()}
    stamp = lowered.get(TIMESTAMP_HEADER.lower(), "")
    given = lowered.get(SIGNATURE_HEADER.lower(), "")
    if len(body) > MAX_BODY or not stamp.isdigit():
        raise Fault("callback_invalid", "Callback is malformed", 400)
    if not hmac.compare_digest(sign(secret, stamp, body), given):
        raise Fault("callback_signature", "Callback signature is invalid", 401)
    if abs(at.timestamp() - int(stamp)) > MAX_AGE.total_seconds():
        raise Fault("callback_stale", "Callback timestamp is outside the window", 401)
    try:
        data = json.loads(body)
    except ValueError:
        raise Fault("callback_invalid", "Callback is malformed", 400) from None
    keys = ("callback_id", "request_id", "user", "decision", "intent_digest")
    if not isinstance(data, dict) or any(not isinstance(data.get(k), str) for k in keys):
        raise Fault("callback_invalid", "Callback is malformed", 400)
    return data


def decision_id(callback_id: str) -> str:
    return "hook-" + hashlib.sha256(callback_id.encode()).hexdigest()[:32]


def applied(conn: sa.Connection, decision: str) -> bool:
    row = conn.exec_driver_sql(
        "SELECT 1 FROM approval_decisions WHERE decision_id=?", (decision,)
    ).first()
    return row is not None


def decide_callback(
    kernel: "Kernel", config: WebhookConfig, headers: Mapping[str, str], body: bytes
) -> dict[str, Any]:
    """Verify and apply one approve/deny callback, at most once."""
    data = verify(config.secret, headers, body, now())
    principal = config.users.get(data["user"])
    if principal is None:
        raise Fault("callback_user", "The channel user is not mapped to a principal", 403)
    try:
        request = DecisionRequest.model_validate(
            {
                "decision_id": decision_id(data["callback_id"]),
                "decision": data["decision"],
                "intent_digest": data["intent_digest"],
                "reason": data.get("reason") if isinstance(data.get("reason"), str) else None,
            }
        )
    except ValueError:
        raise Fault("callback_invalid", "Callback is malformed", 400) from None
    with kernel.database.engine.begin() as conn, borrow(conn) as tx:
        if applied(conn, request.decision_id):
            raise Fault("callback_replayed", "Callback was already applied", 409)
        voided = approval_requests.record_decision(
            kernel, conn, tx, principal, data["request_id"], request
        )
        result = approval_requests._decided(conn, data["request_id"])
    if voided is not None:
        raise voided
    return result
