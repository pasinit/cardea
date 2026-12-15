"""Signed webhook callbacks against the real approval code and database."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
import test_agent_approvals as approvals
from mcp.client.session import ClientSession
from test_agent_approvals import held_row, proposes, setup, task_of
from test_agent_runs import FakeSession, Tools, submit

from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.service import webhook_channel
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.database import Fault
from cardea.service.kernel import Kernel
from cardea.service.models import now
from cardea.service.webhook_channel import WebhookConfig, decide_callback, sign

kernel, session, tools = approvals.kernel, approvals.session, approvals.tools
SECRET = b"s3cret-value-for-signing"
CONFIG = WebhookConfig(
    "https://hooks.example/x", SECRET, "https://dash.example", {"U1": "approver"}
)


def signed(body: dict[str, Any], at: datetime) -> tuple[dict[str, str], bytes]:
    raw = json.dumps(body).encode()
    stamp = str(int(at.timestamp()))
    return {
        "X-Cardea-Timestamp": stamp,
        "X-Cardea-Signature": sign(SECRET, stamp, raw),
    }, raw


@pytest.mark.loopback
def test_callback_decides_once_through_the_real_code(
    kernel: Kernel,
    tools: Tools,
    session: FakeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup(kernel)

    async def first(client: ClientSession, request: SessionRequest) -> SessionResult:
        return await proposes(client, request)

    session.scripts = [first]
    task_id = submit(kernel, expect=approvals.ONCE, max_tool_calls=1)
    assert AgentRunRuntime(kernel).execute(task_id) == "waiting"
    row = held_row(kernel, task_id)
    at = now()
    monkeypatch.setattr(webhook_channel, "now", lambda: at)
    body = {
        "callback_id": "cb-1",
        "user": "U1",
        "request_id": row["request_id"],
        "decision": "approve",
        "intent_digest": row["intent_digest"],
    }
    headers, raw = signed(body, at)
    assert decide_callback(kernel, CONFIG, headers, raw)["state"] == "approved"
    with kernel.database.read() as conn:
        (count,) = conn.exec_driver_sql("SELECT COUNT(*) FROM approval_decisions").first() or (0,)
    with pytest.raises(Fault) as again:
        decide_callback(kernel, CONFIG, headers, raw)
    assert again.value.code == "callback_replayed"
    with kernel.database.read() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM approval_decisions").first() == (count,)
    assert count == 1
    assert held_row(kernel, task_id)["state"] == "approved"
    # A user the host file does not map is refused before any decision.
    other, raw2 = signed({**body, "callback_id": "cb-2", "user": "U9"}, at)
    with pytest.raises(Fault) as unknown:
        decide_callback(kernel, CONFIG, other, raw2)
    assert unknown.value.code == "callback_user"
    assert task_of(kernel, task_id) is not None
