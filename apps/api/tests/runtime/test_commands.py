"""Command records on the session side (ADR-042): SDK hooks to batches for the kernel.

The hooks are driven with the SDK's own input shapes, and end to end through the real
`ClaudeAgentSession` and SDK control protocol with a stand-in `claude` that calls them.
"""

import asyncio
import hashlib
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import (
    HookContext,
    PostToolUseFailureHookInput,
    PostToolUseHookInput,
    PreToolUseHookInput,
)
from pydantic import ValidationError

from cardea.runtime.activity import AttemptActivity
from cardea.runtime.agent_session import ClaudeAgentSession
from cardea.runtime.commands import (
    MAX_BATCH_BYTES,
    MAX_BATCH_RECORDS,
    MAX_INPUT_BYTES,
    MAX_PENDING,
    CommandBatch,
    CommandRecord,
    CommandRecorder,
)
from cardea.runtime.harness import HarnessRequest, HarnessWorkspace
from cardea.service.tool_endpoint import ToolEndpoint


def harness_request(**changes: object) -> HarnessRequest:
    fields: dict[str, object] = {
        "system_prompt": "system",
        "prompt": "do it",
        "mcp_url": "http://127.0.0.1:4100/mcp",
        "mcp_token": "token",
        "tool_names": ("pages-fetch",),
        "max_turns": 4,
        "max_cost_usd": 0.5,
        "timeout_seconds": 30.0,
        "job_key": "task-1:1",
        **changes,
    }
    return HarnessRequest.model_validate(fields)


CONTEXT: HookContext = {"signal": None}
BASE: dict[str, Any] = {"session_id": "s", "transcript_path": "", "cwd": "/work"}


def before(tool: str, tool_input: object, call: str = "toolu_1") -> PreToolUseHookInput:
    return cast(
        PreToolUseHookInput,
        {
            **BASE,
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": tool_input,
            "tool_use_id": call,
        },
    )


def after(
    tool: str, tool_input: object, response: object, call: str = "toolu_1", **extra: Any
) -> PostToolUseHookInput:
    return cast(
        PostToolUseHookInput,
        {
            **BASE,
            "hook_event_name": "PostToolUse",
            "tool_name": tool,
            "tool_input": tool_input,
            "tool_response": response,
            "tool_use_id": call,
            **extra,
        },
    )


def failed(
    tool: str, tool_input: object, error: str, call: str = "toolu_1"
) -> PostToolUseFailureHookInput:
    return cast(
        PostToolUseFailureHookInput,
        {
            **BASE,
            "hook_event_name": "PostToolUseFailure",
            "tool_name": tool,
            "tool_input": tool_input,
            "tool_use_id": call,
            "error": error,
        },
    )


class Kernel:
    """Stands in for the endpoint: keeps what it is sent, answers with a scripted status."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.statuses: list[int | type[Exception]] = []

    def send(self, body: bytes) -> int:
        outcome = self.statuses.pop(0) if self.statuses else 201
        if not isinstance(outcome, int):
            raise outcome("unreachable")
        if outcome == 201:
            self.bodies.append(body)
        return outcome

    @property
    def records(self) -> list[dict[str, Any]]:
        return [r for body in self.bodies for r in json.loads(body)["records"]]


def recorder(kernel: Kernel, **changes: Any) -> CommandRecorder:
    changes.setdefault("activity", AttemptActivity("task-1", 1))
    return CommandRecorder("http://127.0.0.1:1/commands", "token", send=kernel.send, **changes)


# What a call becomes


def test_a_finished_call_becomes_one_record_with_its_digest_and_size() -> None:
    kernel, response = Kernel(), {"stdout": "hi\n", "stderr": "", "interrupted": False}

    async def scenario() -> None:
        found = recorder(kernel)
        assert await found.before(before("Bash", {"command": "echo hi"}), "toolu_1", CONTEXT) == {}
        done = after("Bash", {"command": "echo hi"}, response, duration_ms=12)
        assert await found.after(done, "toolu_1", CONTEXT) == {}
        await found.flush()

    asyncio.run(scenario())
    (record,) = kernel.records
    output = json.dumps(response, sort_keys=True, separators=(",", ":")).encode()
    assert record == {
        "call_id": "toolu_1",
        "tool": "Bash",
        "input": "echo hi",
        "input_truncated": False,
        "failed": False,
        # The harness reports no exit code for a call that succeeded.
        "exit_code": None,
        # The CLI's own timing of the tool wins over the gap between the hooks.
        "duration_ms": 12,
        "output_bytes": len(output),
        "output_sha256": hashlib.sha256(output).hexdigest(),
        "mcp": False,
    }
    CommandRecord.model_validate(record)


def test_without_the_cli_timing_the_duration_is_the_gap_between_the_hooks() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        await found.before(before("Read", {"file_path": "/work/a"}), "toolu_1", CONTEXT)
        await asyncio.sleep(0.05)
        await found.after(after("Read", {"file_path": "/work/a"}, "text"), "toolu_1", CONTEXT)
        # A call whose start was never seen is recorded with no duration.
        await found.after(after("Read", {"file_path": "/work/b"}, "x", call="t2"), "t2", CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    first, second = kernel.records
    assert 40 <= first["duration_ms"] < 2000 and second["duration_ms"] == 0


def test_a_failed_bash_call_records_its_exit_code() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        command = {"command": "make test"}
        error = "Exit code 2\nmake: *** [test] Error 1"
        await found.failure(failed("Bash", command, error, call="a"), "a", CONTEXT)
        await found.failure(failed("Bash", command, "Exit code -9\n", call="b"), "b", CONTEXT)
        # Only a shell call's failure carries a code, and only as the harness words it.
        await found.failure(failed("Bash", command, "Command timed out", call="c"), "c", CONTEXT)
        await found.failure(
            failed("Edit", {"file_path": "x"}, "Exit code 7", call="d"), "d", CONTEXT
        )
        await found.flush()

    asyncio.run(scenario())
    codes = [(r["tool"], r["failed"], r["exit_code"]) for r in kernel.records]
    assert codes == [
        ("Bash", True, 2),
        ("Bash", True, -9),
        ("Bash", True, None),
        ("Edit", True, None),
    ]
    error = "Exit code 2\nmake: *** [test] Error 1"
    assert kernel.records[0]["output_bytes"] == len(error)
    assert kernel.records[0]["output_sha256"] == hashlib.sha256(error.encode()).hexdigest()


def test_each_tool_keeps_the_input_that_identifies_the_call() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        calls: list[tuple[str, object]] = [
            ("Bash", {"command": "ls -la", "description": "list"}),
            ("Read", {"file_path": "/work/app/main.py", "offset": 1}),
            ("Edit", {"file_path": "/work/app/main.py", "old_string": "a", "new_string": "b"}),
            ("Grep", {"pattern": "TODO", "path": "."}),
        ]
        for index, (tool, tool_input) in enumerate(calls):
            await found.after(after(tool, tool_input, "ok", call=f"t{index}"), f"t{index}", CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    assert [r["input"] for r in kernel.records] == [
        "ls -la",
        "/work/app/main.py",
        "/work/app/main.py",
        '{"path":".","pattern":"TODO"}',
    ]


def test_a_cardea_tool_is_recorded_without_its_arguments() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        tool_input = {"repo": "app", "body": "possibly redacted by the content gate"}
        await found.after(after("mcp__cardea__env-try", tool_input, {"ok": True}), "t", CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    (record,) = kernel.records
    # The call has a receipt that holds its arguments; no second copy here.
    assert record["mcp"] is True and record["input"] == "" and record["tool"].startswith("mcp__")
    assert record["input_truncated"] is False


def test_an_input_is_sent_up_to_sixteen_kib_and_cut_on_a_character_boundary() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        # Past the 2 KiB the kernel stores: the rules still see it all.
        await found.after(after("Bash", {"command": "x" * 5000}, "ok", call="a"), "a", CONTEXT)
        await found.after(after("Bash", {"command": "é" * 10000}, "ok", call="b"), "b", CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    whole, cut = kernel.records
    assert whole["input"] == "x" * 5000 and whole["input_truncated"] is False
    assert cut["input_truncated"] is True
    assert len(cut["input"].encode()) <= MAX_INPUT_BYTES == 16384
    assert cut["input"] == "é" * 8192
    for body in kernel.bodies:
        assert len(body) <= MAX_BATCH_BYTES


def test_secrets_never_reach_the_record() -> None:
    kernel = Kernel()
    activity = AttemptActivity("task-1", 1)
    activity.redact("tok-0123456789abcdef")

    async def scenario() -> None:
        found = recorder(kernel, activity=activity)
        commands = [
            "curl -H 'Authorization: Bearer abcdef0123456789' https://x.invalid",  # gitleaks:allow
            "echo tok-0123456789abcdef > /tmp/x",
            "export API_KEY=hunter2hunter2",
        ]
        for index, command in enumerate(commands):
            call = f"t{index}"
            await found.after(after("Bash", {"command": command}, "", call=call), call, CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    text = json.dumps(kernel.records)
    for secret in ("abcdef0123456789", "tok-0123456789abcdef", "hunter2hunter2"):
        assert secret not in text
    assert "[redacted]" in text


def test_hooks_never_block_or_raise() -> None:
    kernel = Kernel()
    found = recorder(kernel)

    async def scenario() -> None:
        # A hook that cannot make sense of its input still answers with an empty result.
        assert await found.after(cast(Any, {"tool_name": None}), None, CONTEXT) == {}
        assert await found.failure(cast(Any, {}), None, CONTEXT) == {}
        assert await found.before(cast(Any, {}), None, CONTEXT) == {}
        assert await found.after(after("Bash", {"command": "x"}, "o"), "t", CONTEXT) == {}
        await found.flush()

    asyncio.run(scenario())
    assert found.dropped == 2 and len(kernel.records) == 1


def test_the_hooks_cover_every_tool_on_the_three_events() -> None:
    hooks = recorder(Kernel()).hooks()
    assert set(hooks) == {"PreToolUse", "PostToolUse", "PostToolUseFailure"}
    for matchers in hooks.values():
        (matcher,) = matchers
        assert matcher.matcher is None and len(matcher.hooks) == 1


def test_a_record_is_checked_against_its_bounds() -> None:
    good = {
        "tool": "Bash",
        "input": "x",
        "input_truncated": False,
        "failed": False,
        "duration_ms": 1,
        "output_bytes": 0,
        "output_sha256": "0" * 64,
    }
    assert CommandRecord.model_validate(good).exit_code is None
    for bad in (
        {**good, "input": "é" * (MAX_INPUT_BYTES // 2 + 1)},
        {**good, "output_sha256": "x" * 64},
        {**good, "duration_ms": -1},
        {**good, "extra": 1},
        {**good, "tool": ""},
    ):
        with pytest.raises(ValidationError):
            CommandRecord.model_validate(bad)
    with pytest.raises(ValidationError):
        CommandBatch.model_validate({"records": []})
    with pytest.raises(ValidationError):
        CommandBatch.model_validate({"records": [good] * (MAX_BATCH_RECORDS + 1)})


# Batches


def test_records_go_out_in_order_in_batches_within_both_bounds() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        found = recorder(kernel)
        for index in range(600):
            call = f"c{index:04d}"
            # Large inputs make the byte bound bite before the count bound.
            command = f"{index:04d} " + "x" * (2000 if index >= 300 else 5)
            await found.after(after("Bash", {"command": command}, "o", call=call), call, CONTEXT)
        await found.flush()

    asyncio.run(scenario())
    assert [r["call_id"] for r in kernel.records] == [f"c{i:04d}" for i in range(600)]
    sizes = [len(body) for body in kernel.bodies]
    counts = [len(json.loads(body)["records"]) for body in kernel.bodies]
    assert max(sizes) <= MAX_BATCH_BYTES == 262144 and max(counts) <= MAX_BATCH_RECORDS == 256
    assert counts[0] == 256
    # The byte bound split the large records into more batches than the count bound alone.
    assert len(kernel.bodies) > 3


def test_a_full_batch_is_sent_at_once_and_the_rest_on_the_interval_or_at_the_end() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        async with recorder(kernel, interval=60) as found:
            for index in range(MAX_BATCH_RECORDS):
                call = f"c{index}"
                await found.after(after("Read", {"file_path": "a"}, "o", call=call), call, CONTEXT)
            await asyncio.sleep(0.2)
            assert len(kernel.records) == MAX_BATCH_RECORDS
            await found.after(after("Read", {"file_path": "a"}, "o", call="last"), "last", CONTEXT)
            assert len(kernel.records) == MAX_BATCH_RECORDS
        # Leaving the session sends what is left.
        assert len(kernel.records) == MAX_BATCH_RECORDS + 1

    asyncio.run(scenario())


def test_records_wait_for_the_interval() -> None:
    kernel = Kernel()

    async def scenario() -> None:
        async with recorder(kernel, interval=0.05) as found:
            await found.after(after("Read", {"file_path": "a"}, "o"), "t", CONTEXT)
            for _ in range(100):
                if kernel.records:
                    break
                await asyncio.sleep(0.02)
            assert len(kernel.records) == 1

    asyncio.run(scenario())


# Sending never fails the session


def test_an_unreachable_kernel_keeps_the_records_for_the_next_flush() -> None:
    kernel = Kernel()
    kernel.statuses = [ConnectionRefusedError, 503]

    async def scenario() -> None:
        found = recorder(kernel)
        for call in ("a", "b"):
            await found.after(after("Read", {"file_path": call}, "o", call=call), call, CONTEXT)
        await found.flush()
        await found.flush()
        assert kernel.records == []
        await found.flush()
        assert [r["call_id"] for r in kernel.records] == ["a", "b"]
        assert found.sent == 2 and found.refused == 0

    asyncio.run(scenario())


def test_a_refused_batch_is_dropped_and_counted() -> None:
    kernel = Kernel()
    kernel.statuses = [422]

    async def scenario() -> None:
        found = recorder(kernel)
        await found.after(after("Read", {"file_path": "a"}, "o", call="a"), "a", CONTEXT)
        await found.flush()
        await found.after(after("Read", {"file_path": "b"}, "o", call="b"), "b", CONTEXT)
        await found.flush()
        assert found.refused == 1 and found.sent == 1

    asyncio.run(scenario())
    assert [r["call_id"] for r in kernel.records] == ["b"]


def test_a_long_outage_is_bounded() -> None:
    async def scenario() -> None:
        found = recorder(Kernel())
        for index in range(MAX_PENDING + 10):
            call = f"c{index}"
            await found.after(after("Read", {"file_path": "a"}, "o", call=call), call, CONTEXT)
        assert found.recorded == MAX_PENDING + 10 and found.dropped == 10

    asyncio.run(scenario())


def test_logs_name_the_problem_but_never_the_endpoint_or_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kernel = Kernel()
    kernel.statuses = [ConnectionRefusedError]

    async def scenario() -> None:
        found = recorder(kernel)
        secret_command = {"command": "echo do-not-log-this"}
        await found.after(after("Bash", secret_command, "o"), "t", CONTEXT)
        await found.flush()

    caplog.set_level("DEBUG")
    asyncio.run(scenario())
    assert "do-not-log-this" not in caplog.text and "127.0.0.1" not in caplog.text
    assert [getattr(r, "reason", None) for r in caplog.records if r.name == "cardea.attempt"] == [
        "ConnectionRefusedError"
    ]


# The real session, through the SDK's control protocol

# A stand-in `claude`: answers the SDK's initialize request, then, for the prompt, calls the
# registered hooks the way the CLI does around three tool calls, and ends with a result.
FAKE_CLAUDE = r"""
import json, os, sys

if "-v" in sys.argv or "--version" in sys.argv:
    print("2.1.286 (Claude Code)")
    raise SystemExit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
replies = []


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def receive():
    line = sys.stdin.readline()
    return json.loads(line) if line else None


hooks = {}
count = 0


def hook(event, call, **fields):
    global count
    for matcher in hooks.get(event, []):
        for callback in matcher["hookCallbackIds"]:
            count += 1
            send({
                "type": "control_request",
                "request_id": f"fake-{count}",
                "request": {
                    "subtype": "hook_callback",
                    "callback_id": callback,
                    "tool_use_id": call,
                    "input": {
                        "session_id": "s", "transcript_path": "", "cwd": ".",
                        "hook_event_name": event, "tool_use_id": call, **fields,
                    },
                },
            })
            while True:
                reply = receive()
                if reply is None:
                    raise SystemExit(3)
                if reply.get("type") == "control_response":
                    replies.append(reply["response"])
                    break


while True:
    message = receive()
    if message is None:
        break
    if message.get("type") == "control_request":
        request = message["request"]
        if request["subtype"] == "initialize":
            hooks = request.get("hooks") or {}
        send({"type": "control_response", "response": {
            "subtype": "success", "request_id": message["request_id"], "response": {}}})
    elif message.get("type") == "user":
        # What the CLI, and so the agent's shell, is given: environment, arguments and the
        # files of its working directory.
        files = {}
        for root, _, names in os.walk(os.getcwd()):
            for name in names:
                path = os.path.join(root, name)
                try:
                    files[path] = open(path, errors="replace").read(1 << 20)
                except OSError:
                    pass
        with open(os.path.join(HERE, "seen.json"), "w") as out:
            json.dump({"env": dict(os.environ), "argv": sys.argv, "files": files}, out)
        hook("PreToolUse", "t1", tool_name="Bash", tool_input={"command": "make test"})
        hook("PostToolUse", "t1", tool_name="Bash", tool_input={"command": "make test"},
             tool_response={"stdout": "ok\n", "stderr": "", "interrupted": False}, duration_ms=41)
        hook("PreToolUse", "t2", tool_name="Bash", tool_input={"command": "cat /nope"})
        hook("PostToolUseFailure", "t2", tool_name="Bash", tool_input={"command": "cat /nope"},
             error="Exit code 1\ncat: /nope: No such file", is_interrupt=False)
        hook("PreToolUse", "t3", tool_name="mcp__cardea__env-try", tool_input={"repo": "app"})
        hook("PostToolUse", "t3", tool_name="mcp__cardea__env-try", tool_input={"repo": "app"},
             tool_response=[{"type": "text", "text": "{}"}])
        with open(os.path.join(HERE, "replies.json"), "w") as out:
            json.dump(replies, out)
        send({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1,
              "duration_api_ms": 1, "num_turns": 1, "session_id": "s", "result": "done",
              "total_cost_usd": 0.0, "usage": {}})
        break
"""


@pytest.mark.loopback
def test_a_workspace_session_records_its_calls_through_the_sdk_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
    fake.chmod(0o755)
    registry = tmp_path / "repositories.json"
    registry.write_text(json.dumps({"repositories": {}}))
    registry.chmod(0o600)
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(registry))
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    options = ClaudeAgentSession.options
    monkeypatch.setattr(
        ClaudeAgentSession,
        "options",
        lambda self, request, workdir: {**options(self, request, workdir), "cli_path": str(fake)},
    )
    received: list[bytes] = []

    async def record(body: bytes) -> dict[str, Any]:
        received.append(body)
        return {"stored": len(json.loads(body)["records"])}

    async def no_call(*_: Any) -> Any:
        raise AssertionError("the stand-in CLI never calls a Cardea tool")

    endpoint_tokens: dict[str, str] = {}
    with ToolEndpoint([], no_call, commands=record) as endpoint:
        endpoint_tokens |= {"tool": endpoint.token, "commands": endpoint.commands_token}
        space = HarnessWorkspace(
            repositories=(),
            upload_url=endpoint.upload_url,
            commands_url=endpoint.commands_url,
            commands_token=endpoint.commands_token,
        )
        session = ClaudeAgentSession(model="m", oauth_token="secret-token")
        request = harness_request(workspace=space, mcp_token=endpoint.token)
        result = asyncio.run(session.run(request))
        # Not in the options either: environment, MCP servers, prompt, anything.
        assert endpoint.commands_token not in json.dumps(
            session.options(request, tmp_path), default=str
        )
    assert result.success and result.text == "done"
    records = [r for body in received for r in json.loads(body)["records"]]
    assert [(r["tool"], r["failed"], r["exit_code"], r["mcp"]) for r in records] == [
        ("Bash", False, None, False),
        ("Bash", True, 1, False),
        ("mcp__cardea__env-try", False, None, True),
    ]
    assert [r["input"] for r in records] == ["make test", "cat /nope", ""]
    assert [r["call_id"] for r in records] == ["t1", "t2", "t3"]
    assert records[0]["duration_ms"] == 41
    # Every hook answered with an empty result: nothing was blocked or changed.
    replies = json.loads((tmp_path / "replies.json").read_text())
    assert len(replies) == 6 and all(r["subtype"] == "success" for r in replies)
    assert all(r["response"] == {} for r in replies)
    # What the CLI saw, which is all the agent's shell can see: the tool token is there (it
    # is how `cardea-change` uploads), but the commands token never is. If it were, the
    # shell could forge a record under a call's id, or fill the attempt's bound with noise.
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert endpoint_tokens["tool"] in json.dumps(seen["env"])
    assert seen["env"]["CARDEA_UPLOAD_TOKEN"] == endpoint_tokens["tool"]
    assert endpoint_tokens["commands"] != endpoint_tokens["tool"]
    assert seen["files"], "the working directory has the workspace's tools"
    assert endpoint_tokens["commands"] not in json.dumps(seen)


def test_hooks_are_registered_only_for_a_session_with_a_commands_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import claude_agent_sdk

    seen: list[Any] = []

    async def query(*, prompt: str, options: Any) -> AsyncIterator[Any]:
        seen.append(options.hooks)
        return
        yield  # an empty message stream

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    registry = tmp_path / "repositories.json"
    registry.write_text(json.dumps({"repositories": {}}))
    registry.chmod(0o600)
    monkeypatch.setenv("CARDEA_REPOSITORIES", str(registry))
    session = ClaudeAgentSession(model="m", oauth_token="secret")
    plain = HarnessWorkspace(repositories=(), upload_url="http://127.0.0.1:1/objects")
    recording = HarnessWorkspace(
        repositories=(),
        upload_url="http://127.0.0.1:1/objects",
        commands_url="http://127.0.0.1:1/c",
        commands_token="commands-token-0123456789",
    )
    for request in (harness_request(), harness_request(workspace=plain)):
        asyncio.run(session.run(request))
    asyncio.run(session.run(harness_request(workspace=recording)))
    assert seen[:2] == [None, None]
    assert seen[2] is not None and set(seen[2]) == {
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
    }


def test_the_commands_url_and_token_come_together_and_the_token_is_not_shown() -> None:
    upload = "http://127.0.0.1:1/objects"
    with pytest.raises(ValidationError, match="together"):
        HarnessWorkspace(repositories=(), upload_url=upload, commands_url="http://127.0.0.1:1/c")
    with pytest.raises(ValidationError, match="together"):
        HarnessWorkspace(repositories=(), upload_url=upload, commands_token="commands-token-0123")
    space = HarnessWorkspace(
        repositories=(),
        upload_url=upload,
        commands_url="http://127.0.0.1:1/c",
        commands_token="commands-token-0123456789",
    )
    assert "commands-token-0123456789" not in repr(space)
    # It does travel in the request document, which is how a confined worker receives it.
    document = harness_request(workspace=space).model_dump(mode="json")
    assert document["workspace"]["commands_token"] == "commands-token-0123456789"


def test_the_worker_scrubs_the_commands_token_from_its_logs() -> None:
    from cardea.hosts import session_worker

    class Capture:
        requests: list[HarnessRequest] = []

        async def run(self, request: HarnessRequest) -> Any:
            self.requests.append(request)
            raise RuntimeError("stop")

    space = HarnessWorkspace(
        repositories=(),
        upload_url="http://127.0.0.1:1/objects",
        commands_url="http://127.0.0.1:1/c",
        commands_token="commands-token-0123456789",
    )
    document = {"request": harness_request(workspace=space).model_dump(mode="json")}
    attempt = AttemptActivity("worker", 0)
    capture = Capture()
    session_worker.KINDS["capture"] = lambda document: capture
    try:
        result = session_worker.run(document, "capture", attempt)
    finally:
        del session_worker.KINDS["capture"]
    assert result.failure_reason == "harness_error"
    assert capture.requests[0].workspace is not None
    assert (
        attempt.scrub("sent commands-token-0123456789 to the kernel")
        == "sent [redacted] to the kernel"
    )
