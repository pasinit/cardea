"""Owner questions and approvals through a signed webhook."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cardea.service import approval_requests, webhook_channel
from cardea.service.database import Database, Fault
from cardea.service.owner_notice import Notice
from cardea.service.webhook_channel import (
    FallbackSender,
    WebhookConfig,
    WebhookSender,
    decide_callback,
    sign,
    verify,
)

SECRET = b"s3cret-value-for-signing"
T0 = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
CONFIG = WebhookConfig(
    "https://hooks.example/x", SECRET, "https://dash.example/needs", {"U1": "owner-1"}
)
NOTICE = Notice("ns", "rec-1", "A title", "start", "2026-12-15T09:00:00+00:00", "Q?", "key-1")


def sender(post: Any) -> WebhookSender:
    return WebhookSender(CONFIG, timedelta(hours=24), timedelta(days=1), 10, post, lambda: T0)


def test_outbound_is_signed_and_holds_no_secret() -> None:
    seen: list[tuple[str, bytes, dict[str, str]]] = []

    def post(url: str, body: bytes, headers: Any) -> int:
        seen.append((url, body, dict(headers)))
        return 200

    sender(post).send(NOTICE)
    url, body, headers = seen[0]
    assert url == CONFIG.url
    assert SECRET not in body and b"s3cret" not in body
    stamp = headers["X-Cardea-Timestamp"]
    assert headers["X-Cardea-Signature"] == sign(SECRET, stamp, body)
    assert json.loads(body)["link"] == CONFIG.dashboard_url


def test_unreachable_channel_falls_back_to_email() -> None:
    mailed: list[Notice] = []
    email = SimpleNamespace(send=mailed.append)

    def down(url: str, body: bytes, headers: Any) -> int:
        raise OSError("unreachable")

    primary = sender(down)
    FallbackSender(primary, email).send(NOTICE)
    assert mailed == [NOTICE]
    with pytest.raises(OSError):
        FallbackSender(primary, None).send(NOTICE)
    with pytest.raises(ConnectionError):
        FallbackSender(sender(lambda *a: 500), None).send(NOTICE)


def signed(body: dict[str, Any], at: datetime = T0, secret: bytes = SECRET) -> tuple[Any, bytes]:
    raw = json.dumps(body).encode()
    stamp = str(int(at.timestamp()))
    headers = {"X-Cardea-Timestamp": stamp, "X-Cardea-Signature": sign(secret, stamp, raw)}
    return headers, raw


CALLBACK = {
    "callback_id": "cb-1",
    "request_id": "req-1",
    "user": "U1",
    "decision": "approve",
    "intent_digest": "d" * 64,
}


def test_verify_refuses_bad_signature_stale_and_malformed() -> None:
    headers, raw = signed(CALLBACK)
    assert verify(SECRET, headers, raw, T0)["callback_id"] == "cb-1"
    with pytest.raises(Fault) as bad:
        verify(SECRET, headers, raw + b" ", T0)
    assert bad.value.code == "callback_signature"
    other, raw2 = signed(CALLBACK, secret=b"another-secret")
    with pytest.raises(Fault):
        verify(SECRET, other, raw2, T0)
    with pytest.raises(Fault) as stale:
        verify(SECRET, headers, raw, T0 + timedelta(minutes=6))
    assert stale.value.code == "callback_stale"
    partial, raw3 = signed({"callback_id": "x"})
    with pytest.raises(Fault) as shape:
        verify(SECRET, partial, raw3, T0)
    assert shape.value.code == "callback_invalid"


def test_callback_is_applied_once_and_replay_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = Database(tmp_path / "k.db")
    database.migrate()
    kernel = SimpleNamespace(database=database)
    calls: list[tuple[str, str]] = []
    done: set[str] = set()

    def record(kernel: Any, conn: Any, tx: Any, approver: str, request_id: str, body: Any) -> None:
        calls.append((approver, request_id))
        done.add(body.decision_id)

    monkeypatch.setattr(approval_requests, "record_decision", record)
    monkeypatch.setattr(webhook_channel, "applied", lambda conn, decision: decision in done)
    monkeypatch.setattr(approval_requests, "_decided", lambda conn, rid: {"request_id": rid})
    monkeypatch.setattr(webhook_channel, "now", lambda: T0)
    headers, raw = signed(CALLBACK)
    assert decide_callback(kernel, CONFIG, headers, raw) == {"request_id": "req-1"}  # type: ignore[arg-type]
    with pytest.raises(Fault) as again:
        decide_callback(kernel, CONFIG, headers, raw)  # type: ignore[arg-type]
    assert again.value.code == "callback_replayed"
    assert calls == [("owner-1", "req-1")]
    stranger, raw4 = signed({**CALLBACK, "callback_id": "cb-2", "user": "U9"})
    with pytest.raises(Fault) as unknown:
        decide_callback(kernel, CONFIG, stranger, raw4)  # type: ignore[arg-type]
    assert unknown.value.code == "callback_user"
