# ruff: noqa: F811 - the `kernel` and `session` fixtures are shared with test_groups
"""Artifact claims of a group member that is removed or draining (ADR-044 decision 5, as
ADR-034 decision 1.5 for record claims); portable fakes only. Fixtures come from the
agent-group tests."""

import json
import time
from datetime import timedelta
from typing import Any

import pytest
from mcp.client.session import ClientSession
from test_agent_runs import FakeSession, call
from test_group_drain import members
from test_groups import (  # noqa: F401 - pytest fixtures
    kernel,
    manifest,
    pool,
    put,
    rows,
    session,
)

from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.kernel import Kernel
from cardea.service.models import RIGHTS, AgentRunRequest, now
from cardea.service.records import stamp


def may_claim(kernel: Kernel) -> None:
    """The supervisor, and the platform's ceiling over it, hold the claims rights."""
    expires = time.time() + 3600
    with kernel.database.engine.begin() as conn:
        for principal, mode in (("supervisor", "allow"), ("supervisor", "delegate")):
            for right in ("claims:read", "claims:acquire"):
                conn.exec_driver_sql(
                    "INSERT INTO policies VALUES (?,?,?,?,?)",
                    (principal, "test", right, mode, expires),
                )
        for right in ("claims:read", "claims:acquire"):
            conn.exec_driver_sql(
                "INSERT INTO policies VALUES ('platform','test',?,'allow',?)", (right, expires)
            )


def held(kernel: Kernel, holder: str, key: str, claim_id: str) -> None:
    at = now()
    with kernel.database.engine.begin() as conn:
        conn.exec_driver_sql(
            'INSERT INTO artifact_claims(claim_id,namespace,repository,kind,"key",holder,epoch,'
            "lease_expires_at,created_at) VALUES (?,'test','cardea','path',?,?,1,?,?)",
            (claim_id, key, holder, stamp(at + timedelta(hours=1)), stamp(at)),
        )


def run_claiming(kernel: Kernel, member: str) -> str:
    """A run of this member that may claim, admitted and left unfinished."""
    request = AgentRunRequest.model_validate(
        {
            "request_id": f"{member}.claiming",
            "agent_id": member,
            "namespace": "test",
            "objective": "Claim the design system",
            "instructions": "Claim it.",
            "operations": ["claims.acquire"],
            "grants": [*RIGHTS, "models.invoke", "claims:acquire"],
            "model": "model-a",
        }
    )
    return kernel.submit(kernel.auth.validate("supervisor"), request).task.task_id


def test_a_removed_member_releases_its_artifact_claims(kernel: Kernel) -> None:
    put(kernel, manifest(pool(replicas=2)))
    held(kernel, "desk.worker.0", "docs/", "ac-" + "a" * 32)
    held(kernel, "desk.worker.1", "apps/web/", "ac-" + "b" * 32)
    held(kernel, "desk.worker.1", "src/app.py", "ac-" + "c" * 32)
    put(kernel, manifest(pool(replicas=1)))
    assert members(kernel)["desk.worker.1"] == ("removed", 1)
    states: dict[str, Any] = {
        r[0]: (r[1], r[2])
        for r in rows(
            kernel, "SELECT claim_id,released_at IS NOT NULL,release_reason FROM artifact_claims"
        )
    }
    assert states == {
        "ac-" + "a" * 32: (0, None),
        "ac-" + "b" * 32: (1, "member_removed"),
        "ac-" + "c" * 32: (1, "member_removed"),
    }
    events = [
        json.loads(r[0])
        for r in rows(
            kernel,
            "SELECT payload FROM events WHERE event_type='cardea.artifact.claim_expired' "
            "ORDER BY cursor",
        )
    ]
    assert [(e["data"]["claim_id"], e["data"]["reason"], e["data"]["holder"]) for e in events] == [
        ("ac-" + "b" * 32, "member_removed", "desk.worker.1"),
        ("ac-" + "c" * 32, "member_removed", "desk.worker.1"),
    ]
    assert events[0]["subject"] == "cardea/path/apps/web/"
    # What the removed member held is free for the others, at the next epoch.
    assert rows(kernel, "SELECT COUNT(*) FROM artifact_claims WHERE released_at IS NULL") == [(1,)]


@pytest.mark.loopback
def test_a_draining_member_takes_no_new_artifact_claims(
    kernel: Kernel, session: FakeSession
) -> None:
    may_claim(kernel)
    put(kernel, manifest(pool(replicas=2, drain_timeout_seconds=600)))
    draining = run_claiming(kernel, "desk.worker.1")  # an unfinished run keeps it draining
    staying = run_claiming(kernel, "desk.worker.0")
    put(kernel, manifest(pool(replicas=1, drain_timeout_seconds=600)))
    assert members(kernel)["desk.worker.1"][0] == "draining"
    results: list[Any] = []

    async def claim(client: ClientSession, request: SessionRequest) -> SessionResult:
        results.append(await call(client, "claims-acquire", kind="name", key="design-system"))
        return SessionResult(text="Done.", is_error=False)

    session.scripts = [claim, claim]
    assert AgentRunRuntime(kernel).execute(draining) == "succeeded"
    assert AgentRunRuntime(kernel).execute(staying) == "succeeded"
    refused, taken = results
    assert refused.is_error and "member_draining" in str(refused.content)
    assert not taken.is_error
    assert rows(kernel, "SELECT holder FROM artifact_claims") == [("desk.worker.0",)]
