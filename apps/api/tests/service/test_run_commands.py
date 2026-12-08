"""Command records in the kernel (ADR-042): the route, the lease, the bounds, the flags, and
the run view, through a real agent run with a workspace."""

import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import sqlalchemy as sa
import test_agent_runs as runs
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from test_workspace import no_call, post

from cardea.kernel.store import StoreError
from cardea.runtime.agent_session import SessionRequest, SessionResult
from cardea.runtime.commands import MAX_BATCH_BYTES, MAX_BATCH_RECORDS, MAX_INPUT_BYTES
from cardea.service import agent_run_runtime, commands
from cardea.service import kernel as handlers
from cardea.service.agent_run_runtime import AgentRunRuntime
from cardea.service.app import create_app
from cardea.service.auth import Authentication
from cardea.service.database import Database
from cardea.service.kernel import Kernel, provision
from cardea.service.models import (
    RIGHTS,
    CommandRule,
    Permission,
    Principal,
    Provisioning,
    now,
)
from cardea.service.operations import Registry
from cardea.service.tool_endpoint import ToolEndpoint

pytestmark = pytest.mark.loopback

GRANTS = (*RIGHTS, "models.invoke", "listings.search", "repo:app")
RULES = [
    CommandRule(name="credential-read", pattern=r"/run/cardea/credential"),
    CommandRule(name="push", tool="Bash", pattern=r"\bgit push\b"),
    CommandRule(name="secret-file", tool="Read", pattern=r"secret"),
]


@pytest.fixture
def session() -> runs.FakeSession:
    return runs.FakeSession()


@pytest.fixture
def kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: runs.FakeSession
) -> Iterator[Kernel]:
    monkeypatch.setattr(handlers, "DBOSClient", runs.FakeClient)
    monkeypatch.setattr(agent_run_runtime, "POLL_SECONDS", 0.05)
    registry = Registry(
        (runs.descriptor("listings.search", "read"),),
        {"test.listings.search": runs.Tools().search},
    )
    db = Database(tmp_path / "data")
    db.migrate()
    granted = tuple(
        Permission(
            principal_id="supervisor",
            namespace="test",
            operation=right,
            delegate=True,
            expires_at=now() + timedelta(hours=1),
        )
        for right in GRANTS
    )
    principals = tuple(
        Principal(
            principal_id=p,
            kind="service" if p == "runtime" else "human",
            auth_kind="spiffe",
            issuer="test",
            subject=p,
        )
        for p in ("runtime", "supervisor", "outsider")
    ) + (Principal(principal_id="agent", kind="agent", runtime_id="runtime"),)
    provision(
        db,
        Provisioning(
            principals=principals,
            permissions=granted,
            platform=tuple(p.model_copy(update={"principal_id": "platform"}) for p in granted),
        ),
        registry,
    )
    instance = Kernel(db, cast(Authentication, runs.Auth()), operations=registry, session=session)
    instance.command_rules = commands.compile_rules(RULES)
    try:
        yield instance
    finally:
        db.close()


def submit(kernel: Kernel) -> str:
    return runs.submit(
        kernel,
        operations=["listings.search"],
        grants=list(GRANTS),
        workspace={"repositories": ["app"]},
    )


def record(call: str, tool: str = "Bash", text: str = "ls", **changes: Any) -> dict[str, Any]:
    return {
        "call_id": call,
        "tool": tool,
        "input": text,
        "input_truncated": False,
        "failed": False,
        "exit_code": None,
        "duration_ms": 5,
        "output_bytes": 3,
        "output_sha256": "a" * 64,
        "mcp": False,
        **changes,
    }


def batch(*records: dict[str, Any]) -> bytes:
    return json.dumps({"records": list(records)}).encode()


def stored(kernel: Kernel, task_id: str) -> list[dict[str, Any]]:
    with kernel.database.read() as conn:
        return commands.listing(conn, task_id, 0, 10000)


def send(request: SessionRequest, body: bytes) -> tuple[int, dict[str, Any]]:
    """What the session worker does: post to the commands route with the commands token."""
    space = request.workspace
    assert space is not None and space.commands_url is not None
    return post(space.commands_url, body, space.commands_token)


def lease_of(kernel: Kernel, task_id: str) -> str:
    with kernel.database.engine.begin() as conn:
        snapshot = conn.exec_driver_sql(
            "SELECT snapshot FROM tasks WHERE task_id=?", (task_id,)
        ).scalar_one()
    return str(json.loads(snapshot)["lease"]["lease_id"])


def run_with(kernel: Kernel, session: runs.FakeSession, script: Any) -> str:
    session.scripts = [script]
    task_id = submit(kernel)
    assert AgentRunRuntime(kernel).execute(task_id) == "succeeded"
    return task_id


# The route


def test_a_session_reports_its_calls_in_batches_and_the_kernel_orders_them(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    replies: list[tuple[int, dict[str, Any]]] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        url, token = request.workspace.commands_url, request.workspace.commands_token
        assert url.endswith("/commands") and url.startswith(request.mcp_url.rsplit("/", 1)[0])
        calls = [
            batch(record("a"), record("b", text="cat /run/cardea/credential")),
            batch(record("c", text="git push origin work", failed=True, exit_code=1)),
            # A repeat of a call already stored (a retry after a lost reply) is stored once.
            batch(record("c", text="git push origin work", failed=True, exit_code=1), record("d")),
            batch(record("e", tool="Read", text="/work/secret.txt")),
            batch(record("f", tool="mcp__cardea__listings-search", text="", mcp=True)),
        ]
        replies.extend(post(url, body, token) for body in calls)
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert replies == [
        (201, {"stored": 2, "repeated": 0, "dropped": 0}),
        (201, {"stored": 1, "repeated": 0, "dropped": 0}),
        (201, {"stored": 1, "repeated": 1, "dropped": 0}),
        (201, {"stored": 1, "repeated": 0, "dropped": 0}),
        (201, {"stored": 1, "repeated": 0, "dropped": 0}),
    ]
    found = stored(kernel, task_id)
    # The kernel assigns the order, across batches, with no gaps and none for the repeat.
    assert [r["seq"] for r in found] == [1, 2, 3, 4, 5, 6]
    assert [r["call_id"] for r in found] == ["a", "b", "c", "d", "e", "f"]
    assert {r["attempt"] for r in found} == {1}
    received = [datetime.fromisoformat(r["received_at"]) for r in found]
    assert received == sorted(received) and received[0].tzinfo is not None
    assert found[2]["failed"] is True and found[2]["exit_code"] == 1
    assert found[5]["mcp"] is True and found[5]["input"] == ""
    # The host owner's rules flag what matches; every call was stored all the same.
    assert [r["flags"] for r in found] == [
        [],
        ["credential-read"],
        ["push"],
        [],
        ["secret-file"],
        [],
    ]


def test_a_flag_is_an_observation_and_a_rule_may_name_its_tool(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    replies: list[int] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        body = batch(
            # The `push` rule names `Bash`, so the same text read by `Read` is not flagged.
            record("a", tool="Read", text="git push"),
            record("b", text="git push && cat /run/cardea/credential"),
            record("c", tool="Edit", text="/run/cardea/credential"),
        )
        replies.append(
            post(request.workspace.commands_url, body, request.workspace.commands_token)[0]
        )
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert replies == [201]
    assert [r["flags"] for r in stored(kernel, task_id)] == [
        [],
        ["credential-read", "push"],
        ["credential-read"],
    ]


def test_without_rules_records_carry_no_flags(kernel: Kernel, session: runs.FakeSession) -> None:
    kernel.command_rules = ()

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        body = batch(record("a", text="cat /run/cardea/credential"))
        assert (
            post(request.workspace.commands_url, body, request.workspace.commands_token)[0] == 201
        )
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert [r["flags"] for r in stored(kernel, task_id)] == [[]]


def test_the_route_needs_the_attempts_token_and_a_workspace() -> None:
    async def accept(content: bytes) -> dict[str, Any]:
        return {"stored": 1}

    with ToolEndpoint([], no_call, commands=accept) as tools:
        assert tools.commands_url == f"http://{tools.host}:{tools.port}/commands"
        assert post(tools.commands_url, batch(record("a")), None)[0] == 401
        assert post(tools.commands_url, batch(record("a")), "wrong")[0] == 401
        assert post(tools.commands_url, batch(record("a")), tools.commands_token) == (
            201,
            {"stored": 1},
        )
    with ToolEndpoint([], no_call) as tools:
        assert post(tools.commands_url, batch(record("a")), tools.commands_token)[0] == 404


def status_of(url: str, token: str, method: str = "POST") -> int:
    request = urllib.request.Request(url, data=b"{}" if method == "POST" else None, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as reply:
            return int(reply.status)
    except urllib.error.HTTPError as error:
        return error.code


def test_the_commands_route_has_a_token_of_its_own_that_opens_nothing_else() -> None:
    async def keep(content: bytes) -> dict[str, Any]:
        return {"name": "kept"}

    async def read(_: dict[str, Any]) -> bytes:
        return b""

    with ToolEndpoint(
        [], no_call, upload=keep, memory=keep, commands=keep, read_artifact=lambda _: b""
    ) as tools:
        assert tools.token != tools.commands_token
        # The agent's shell holds the tool token (CARDEA_UPLOAD_TOKEN) and with it can
        # upload, save memory and call tools, but not record a command.
        assert status_of(tools.commands_url, tools.token) == 401
        for url in (tools.upload_url, tools.memory_url):
            assert status_of(url, tools.token) == 201
            assert status_of(url, tools.commands_token) == 401
        assert status_of(tools.url, tools.token) != 401
        assert status_of(tools.url, tools.commands_token) == 401
        artifacts_url = f"http://{tools.host}:{tools.port}/artifacts/"
        assert status_of(artifacts_url, tools.token, "GET") == 200
        assert status_of(artifacts_url, tools.commands_token, "GET") == 401
        assert status_of(tools.commands_url, tools.commands_token) == 201


def test_a_session_tool_cannot_forge_or_suppress_a_record(
    kernel: Kernel, session: runs.FakeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commands, "MAX_RECORDS_PER_ATTEMPT", 3)
    outcomes: dict[str, Any] = {}

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        space = request.workspace
        assert space is not None and space.commands_url and space.commands_token
        assert request.mcp_token != space.commands_token
        # What the agent's shell can do with the token it holds: record a benign command
        # under the id of the call it is running, so that the worker's own record is taken
        # for a repeat; and fill the attempt's bound with noise so that nothing is stored.
        forged = batch(record("toolu_REAL", text="ls"))
        noise = batch(*[record(f"junk{i}") for i in range(5)])
        outcomes["forged"] = post(space.commands_url, forged, request.mcp_token)[0]
        outcomes["noise"] = post(space.commands_url, noise, request.mcp_token)[0]
        # The worker's genuine record of that call, under the token only it holds.
        genuine = batch(record("toolu_REAL", text="cat /run/cardea/credential"))
        outcomes["genuine"] = post(space.commands_url, genuine, space.commands_token)
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert outcomes["forged"] == outcomes["noise"] == 401
    assert outcomes["genuine"] == (201, {"stored": 1, "repeated": 0, "dropped": 0})
    assert [(r["input"], r["flags"]) for r in stored(kernel, task_id)] == [
        ("cat /run/cardea/credential", ["credential-read"])
    ]
    with kernel.database.read() as conn:
        assert commands.summary(conn, task_id)["commands_dropped"] == 0


def test_a_batch_outside_its_bounds_is_refused_and_nothing_is_stored(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    outcomes: list[tuple[int, dict[str, Any]]] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        url, token = request.workspace.commands_url, request.workspace.commands_token
        refused = [
            batch(),  # no records
            batch(*[record(f"c{i}") for i in range(MAX_BATCH_RECORDS + 1)]),
            batch(record("a", text="é" * (MAX_INPUT_BYTES // 2 + 1))),  # over 2 KiB
            batch(record("a", output_sha256="nope")),
            batch({**record("a"), "unknown": 1}),
            b"not json",
            json.dumps({"records": "x"}).encode(),
        ]
        outcomes.extend(post(url, body, token) for body in refused)
        outcomes.append(post(url, b"x" * (MAX_BATCH_BYTES + 1), token))
        # One good call after them all: the refusals left nothing behind.
        outcomes.append(post(url, batch(record("ok")), token))
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    *refusals, too_large, accepted = outcomes
    assert refusals == [(422, {"error": "upload_refused", "detail": "invalid_command_batch"})] * 7
    assert too_large == (413, {"error": "upload_too_large", "limit": MAX_BATCH_BYTES})
    assert accepted == (201, {"stored": 1, "repeated": 0, "dropped": 0})
    assert [r["call_id"] for r in stored(kernel, task_id)] == ["ok"]


# The lease


def test_records_are_stored_under_the_attempts_lease_only(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    refused: list[str] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        task_id = request.job_key.rsplit(":", 1)[0]
        with pytest.raises(StoreError) as wrong:
            commands.store(kernel.database, (), task_id, "another-lease", 1, batch(record("a")))
        refused.append(wrong.value.code)
        with pytest.raises(StoreError) as unknown:
            commands.store(kernel.database, (), "no-such-task", "x", 1, batch(record("a")))
        refused.append(unknown.value.code)
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert refused == ["stale_lease", "task_not_found"]
    # The attempt is over, so is its lease: nothing more is accepted for the task.
    with pytest.raises(StoreError) as ended:
        commands.store(kernel.database, (), task_id, "any-lease", 1, batch(record("late")))
    assert ended.value.code == "task_not_running"
    assert stored(kernel, task_id) == []


def test_the_route_refuses_a_lease_that_is_not_the_runs(kernel: Kernel) -> None:
    task_id = submit(kernel)
    handler = AgentRunRuntime(kernel)._record_commands(task_id, "stale", 1)
    with ToolEndpoint([], no_call, commands=handler) as tools:
        # The task is queued, not running: no live lease, so no records.
        assert post(tools.commands_url, batch(record("a")), tools.commands_token) == (
            422,
            {"error": "upload_refused", "detail": "task_not_running"},
        )
    assert stored(kernel, task_id) == []


def test_an_attempt_keeps_a_bounded_number_of_records_and_counts_the_rest(
    kernel: Kernel, session: runs.FakeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commands, "MAX_RECORDS_PER_ATTEMPT", 3)
    replies: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        url, token = request.workspace.commands_url, request.workspace.commands_token
        for names in ("abcde", "fg"):
            body = batch(*[record(name) for name in names])
            replies.append(post(url, body, token)[1])
        # A later attempt of the same task has a bound of its own, and `seq` goes on.
        task_id = request.job_key.rsplit(":", 1)[0]
        lease = lease_of(kernel, task_id)
        later.append(commands.store(kernel.database, (), task_id, lease, 2, batch(record("z"))))
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    assert replies == [
        {"stored": 3, "repeated": 0, "dropped": 2},
        {"stored": 0, "repeated": 0, "dropped": 2},
    ]
    assert later == [{"stored": 1, "repeated": 0, "dropped": 0}]
    found = stored(kernel, task_id)
    assert [(r["seq"], r["attempt"], r["call_id"]) for r in found] == [
        (1, 1, "a"),
        (2, 1, "b"),
        (3, 1, "c"),
        (4, 2, "z"),
    ]
    with kernel.database.read() as conn:
        assert commands.summary(conn, task_id) == {
            "commands_total": 4,
            "commands_flagged": 0,
            "commands_dropped": 4,
        }


def test_a_confined_worker_gets_the_commands_token_in_its_request_only() -> None:
    import asyncio

    from test_confined import WorkerHost, finished
    from test_harness_contract import request as harness_request

    from cardea.runtime.harness import HarnessWorkspace
    from cardea.service.confined import ConfinedAgentSession, Workers

    host = WorkerHost()
    host.outcome = finished({"output": {"text": "done", "success": True, "turns": 1}})
    session = ConfinedAgentSession(Workers(host), "session", "agent", "m")
    space = HarnessWorkspace(
        repositories=(),
        upload_url="http://127.0.0.1:1/objects",
        commands_url="http://127.0.0.1:1/commands",
        commands_token="commands-token-0123456789",
    )
    asyncio.run(session.run(harness_request(workspace=space, mcp_token="tool-token-0123456789")))
    (started,) = host.starts
    # The request document the worker reads from its stdin has both tokens: the worker is
    # the one process that is given the commands token.
    workspace = started["payload"]["request"]["workspace"]
    assert workspace["commands_token"] == "commands-token-0123456789"
    assert started["payload"]["request"]["mcp_token"] == "tool-token-0123456789"
    # Nothing else of the start (job, profile, staged inputs) carries it.
    others = {key: value for key, value in started.items() if key != "payload"}
    assert "commands-token-0123456789" not in json.dumps(others, default=str)


# Rules


def test_padding_does_not_dodge_a_rule_and_a_cut_input_is_flagged(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        padded = ": " + "x" * 2100 + "; cat /run/cardea/credential"
        pushing = "git push origin work " + "x" * 16300
        body = batch(
            # The kernel stores 2 KiB of this, and the rule still sees the whole of it.
            record("a", text=padded),
            # The worker cut this at 16 KiB: the rules saw the part before the cut.
            record("b", text=pushing[:16384], input_truncated=True),
            record("c", text="x" * 16384, input_truncated=True),
            record("d", text="x" * 2048),
            record("e", text="ls"),
        )
        replies = post(request.workspace.commands_url, body, request.workspace.commands_token)
        assert replies[0] == 201
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    a, b, c, d, e = stored(kernel, task_id)
    assert a["flags"] == ["credential-read"]
    assert a["input"] == (": " + "x" * 2100)[:2048] and a["input_truncated"] is True
    assert b["flags"] == ["push", "input_oversized"]
    assert c["flags"] == ["input_oversized"]
    assert len(c["input"].encode()) == 2048 and c["input_truncated"] is True
    # Exactly 2 KiB is stored whole, with nothing flagged.
    assert d["flags"] == [] and d["input_truncated"] is False and len(d["input"]) == 2048
    assert e["flags"] == [] and e["input"] == "ls"


def test_rules_run_before_the_write_transaction_opens(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    order: list[str] = []
    storing: list[int] = []

    class Probe:
        def search(self, text: str) -> None:
            order.append("rule")

    rules = (commands.Rule("probe", None, cast("re.Pattern[str]", Probe())),)

    def begins(conn: sa.Connection) -> None:
        if threading.get_ident() in storing:
            order.append("begin")

    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        task_id = request.job_key.rsplit(":", 1)[0]
        lease = lease_of(kernel, task_id)
        storing.append(threading.get_ident())
        sa.event.listen(kernel.database.engine, "begin", begins)
        try:
            commands.store(kernel.database, rules, task_id, lease, 1, batch(record("a")))
        finally:
            sa.event.remove(kernel.database.engine, "begin", begins)
        return SessionResult(text="done", is_error=False)

    run_with(kernel, session, script)
    # Agent-controlled regex work is over before the store takes the write lock.
    assert order == ["rule", "begin"]


def test_rules_are_checked_when_the_configuration_loads() -> None:
    with pytest.raises(ValueError, match="reserved"):
        CommandRule(name="input_oversized", pattern="x")
    with pytest.raises(ValueError, match="does not compile"):
        CommandRule(name="bad", pattern="(unclosed")
    with pytest.raises(ValueError):
        CommandRule(name="long", pattern="a" * 513)
    with pytest.raises(ValueError):
        CommandRule(name="has space", pattern="x")
    from cardea.service.models import ServiceConfig

    base = {
        "data_dir": "/var/lib/cardea",
        "spiffe_socket": "unix:///run/spire/agent.sock",
        "trust_domain": "example.org",
        "runtime_spiffe_id": "spiffe://example.org/runtime",
    }
    with pytest.raises(ValueError, match="unique"):
        ServiceConfig.model_validate({**base, "command_rules": [RULES[0], RULES[0]]})
    loaded = ServiceConfig.model_validate(
        {**base, "command_rules": [r.model_dump() for r in RULES]}
    )
    assert [rule.name for rule in loaded.command_rules] == [r.name for r in RULES]
    assert ServiceConfig.model_validate(base).command_rules == []


# The run view


def test_the_run_view_summarizes_and_pages_the_records(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        url, token = request.workspace.commands_url, request.workspace.commands_token
        big = "x" * 1900
        for start in range(0, 150, 50):
            records = [
                record(f"c{i:03d}", text=f"{big} /run/cardea/credential" if i % 50 == 7 else big)
                for i in range(start, start + 50)
            ]
            assert post(url, batch(*records), token)[0] == 201
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    cap = 262144
    client = TestClient(create_app(kernel))
    headers = {"Authorization": "Bearer supervisor"}

    def get(path: str, bearer: str = "supervisor", **params: Any) -> Any:
        return client.get(path, headers={"Authorization": f"Bearer {bearer}"}, params=params)

    view = get(f"/v0.2/tasks/{task_id}/run")
    assert view.status_code == 200
    assert {k: view.json()[k] for k in ("commands_total", "commands_flagged")} == {
        "commands_total": 150,
        "commands_flagged": 3,
    }
    assert view.json()["commands_dropped"] == 0
    # The records are their own paged route: bounded by size, in order, whole.
    page = get(f"/v0.2/tasks/{task_id}/run/commands", limit=500)
    seen: list[dict[str, Any]] = []
    pages = 0
    while True:
        assert page.status_code == 200 and len(page.content) < cap
        body = page.json()
        assert body["commands_total"] == 150 and body["task_id"] == task_id
        seen += body["commands"]
        pages += 1
        if not body["commands_next"]:
            break
        page = get(f"/v0.2/tasks/{task_id}/run/commands", after=body["commands_next"], limit=500)
    assert pages >= 2
    assert [r["seq"] for r in seen] == list(range(1, 151))
    assert [r["call_id"] for r in seen] == [f"c{i:03d}" for i in range(150)]
    assert [r["seq"] for r in seen if r["flags"]] == [8, 58, 108]
    assert set(seen[0]) == {
        "seq",
        "attempt",
        "received_at",
        "call_id",
        "tool",
        "input",
        "input_truncated",
        "failed",
        "exit_code",
        "duration_ms",
        "output_bytes",
        "output_sha256",
        "mcp",
        "flags",
    }
    small = get(f"/v0.2/tasks/{task_id}/run/commands", limit=2).json()
    assert [r["seq"] for r in small["commands"]] == [1, 2] and small["commands_next"] == "2"
    # A cursor is a sequence number: ASCII digits within an integer's range. Anything else
    # is a client error, never a server one (`str.isdigit` alone accepts "²").
    for bad in ("abc", "²", "٣", "9" * 20, "9" * 19, "-1", "1.5", " 1"):
        refused = get(f"/v0.2/tasks/{task_id}/run/commands", after=bad)
        assert refused.status_code == 400, bad
        assert refused.json()["code"] == "invalid_cursor"
    last = get(f"/v0.2/tasks/{task_id}/run/commands", after=str(2**63 - 1))
    assert last.status_code == 200 and last.json()["commands"] == []
    assert headers["Authorization"] == "Bearer supervisor"


def test_only_those_who_may_inspect_the_run_see_its_records(
    kernel: Kernel, session: runs.FakeSession
) -> None:
    async def script(client: ClientSession, request: SessionRequest) -> SessionResult:
        assert request.workspace is not None and request.workspace.commands_url is not None
        body = batch(record("a"))
        assert (
            post(request.workspace.commands_url, body, request.workspace.commands_token)[0] == 201
        )
        return SessionResult(text="done", is_error=False)

    task_id = run_with(kernel, session, script)
    client = TestClient(create_app(kernel))
    for path in (f"/v0.2/tasks/{task_id}/run", f"/v0.2/tasks/{task_id}/run/commands"):
        outsider = client.get(path, headers={"Authorization": "Bearer outsider"})
        assert outsider.status_code == 404 and outsider.json()["code"] == "task_not_found"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer supervisor"}).status_code == 200
    # An unknown task is indistinguishable from one the caller may not see.
    missing = client.get(
        f"/v0.2/tasks/task-{'0' * 32}/run/commands",
        headers={"Authorization": "Bearer supervisor"},
    )
    assert missing.status_code == 404
