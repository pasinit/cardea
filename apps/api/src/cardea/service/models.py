"""Explicit v0.2 wire/config records; existing v0.1 task and receipt bytes are preserved."""

import json
import re
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import jsonpointer  # type: ignore[import-untyped]  # ships no type information
import rfc8785
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from cardea.kernel.models import Identifier, ObjectVersion, OperationName, Task, Timestamp
from cardea.runtime.commands import OVERSIZED_FLAG
from cardea.runtime.harness import Effort
from cardea.service.approvals import HostApprovals
from cardea.service.schedule import validate_schedule, zone

# ADR-036 bounds: approval waits per agent run, and the longest wait (30 days).
DEFAULT_APPROVAL_WAITS = 4
MAX_APPROVAL_WAIT = 30 * 24 * 3600

Right = Literal[
    "objects.read",
    "objects.write",
    "tasks.inspect",
    "tasks.cancel",
    "tasks.resume",
    "events.read",
    "tasks.submit",
    "host.sha256",
    "host.copy",
    "models.invoke",
    "tasks.delegate",
    "tasks.schedule",
    # Supervisor-managed agent groups and collections (ADR-034).
    "groups.manage",
    # Create and cancel objectives with acceptance criteria and a verifier (ADR-045).
    "objectives.manage",
]

# An installed agent harness (ADR-033) and a provider model id it may run.
HarnessID = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,31}$")]
ModelID = Annotated[
    str,
    Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$"),
]
# Right `harness.use` on one harness, written `harness:<id>` (ADR-033).
HarnessGrant = Annotated[str, Field(strict=True, pattern=r"^harness:[a-z][a-z0-9-]{0,31}$")]

# A collection name (ADR-034) and an action on its records: `create`, `read`, `update`,
# and in later slices `claim` and transition names.
COLLECTION_NAME = r"[a-z][a-z0-9_-]{0,63}"
RECORD_ACTION = r"[a-z][a-z0-9_]{0,63}"
CollectionName = Annotated[str, Field(strict=True, pattern=f"^{COLLECTION_NAME}$")]
# One action on the records of one collection, written `record:<collection>/<action>`
# like `harness:<id>` (ADR-034 decision 2.3). It authorizes the built-in `records.*`
# operations; the collection itself may not exist yet when the grant is written.
RecordGrant = Annotated[
    str, Field(strict=True, pattern=f"^record:{COLLECTION_NAME}/{RECORD_ACTION}$")
]
RECORD_GRANT_PREFIX = "record:"
# Built-in, in-process record operations (ADR-034). Their authority is the resource-
# qualified grant for the collection and action each call names, checked under the live
# ceiling at every call; the operation name itself is not a grant.
RECORD_OPERATIONS: frozenset[str] = frozenset(
    {
        "records.summary",
        "records.create",
        "records.get",
        "records.query",
        "records.update",
        "records.claim",
        "records.release",
        "records.force_release",
        "records.claimed",
        "records.transition",
    }
)


def record_grant(collection: str, action: str) -> str:
    return f"{RECORD_GRANT_PREFIX}{collection}/{action}"


# The `approve` right on one installed operation, or on one record transition
# (`approve:record:<collection>/<transition>`), inside a task's own ceiling, written
# `approve:<operation>` (ADR-036 item 2): what lets an agent run, such as a reviewer, decide
# that operation's approval requests through the built-in `approvals.decide`.
APPROVE_GRANT_PREFIX = "approve:"
ApproveGrant = Annotated[
    str,
    Field(
        strict=True,
        max_length=160,
        pattern=(
            r"^approve:(?:[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+"
            f"|record:{COLLECTION_NAME}/{RECORD_ACTION})$"
        ),
    ),
]
# Built-in, in-process approval operations (ADR-036 slice 4), authorized per call by an
# `approve:<operation>` grant for the request's operation, never by their own name.
APPROVAL_OPERATIONS: frozenset[str] = frozenset({"approvals.decide"})
# The team message board's built-in operations (board 3). Their authority is the grant
# `board:read`, `board:post` or `board:pin` under the live ceiling, checked at every call;
# the operation name itself is not a grant.
BOARD_GRANT_PREFIX = "board:"
BoardGrant = Annotated[str, Field(strict=True, pattern=r"^board:(read|post|pin)$")]
BOARD_OPERATIONS: frozenset[str] = frozenset(
    {
        "board.post",
        "board.reply",
        "board.read",
        "board.search",
        "board.pin",
        "board.unpin",
        "board.digest",
    }
)
# Claims on artifacts (ADR-044). `claims:read` lists them, `claims:acquire` takes and releases
# the caller's own, and `claims:force_release` (a deviation from the ADR's two actions, so
# that a member's `claims:acquire` never carries the supervisor's act) takes one back from its
# holder. Each is checked under the live ceiling at every call, and a repository key also
# needs `repo:<alias>`; the operation name itself is not a grant.
CLAIMS_GRANT_PREFIX = "claims:"
ClaimsGrant = Annotated[str, Field(strict=True, pattern=r"^claims:(read|acquire|force_release)$")]
CLAIMS_OPERATIONS: frozenset[str] = frozenset(
    {"claims.acquire", "claims.release", "claims.list", "claims.force_release"}
)
# The objective operations (ADR-045). Their authority is the grant `objectives:read`,
# `objectives:create`, `objectives:submit` or `objectives:verdict` under the live ceiling,
# checked at every call; the operation name itself is not a grant. Creating and cancelling
# a root objective is the owner's HTTP route and needs the right `objectives.manage`.
OBJECTIVE_GRANT_PREFIX = "objectives:"
ObjectiveGrant = Annotated[
    str, Field(strict=True, pattern=r"^objectives:(read|create|submit|verdict)$")
]
OBJECTIVE_OPERATIONS: frozenset[str] = frozenset(
    {
        "objectives.get",
        "objectives.list",
        "objectives.create",
        "objectives.submit",
        "objectives.verdict",
    }
)
# Built-in operations whose name is not itself a grant.
BUILTIN_OPERATIONS: frozenset[str] = (
    RECORD_OPERATIONS
    | APPROVAL_OPERATIONS
    | BOARD_OPERATIONS
    | CLAIMS_OPERATIONS
    | OBJECTIVE_OPERATIONS
)


def approve_grant(operation: str) -> str:
    return f"{APPROVE_GRANT_PREFIX}{operation}"


# Right to send mail to one address, written `mail:<address>` (ADR-034 decision 4.2): an
# instance (a principal ID), a pool (`<group>.<pool>`) or a group (`<group>`).
MailGrant = Annotated[str, Field(strict=True, pattern=r"^mail:[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
# Authority over one repository alias from host configuration, written `repo:<alias>`
# (ADR-037). Operations that declare a `repo` resource need it in the live ceiling.
RepoGrant = Annotated[str, Field(strict=True, pattern=r"^repo:[a-z][a-z0-9-]{0,63}$")]
# Right to call one host-owner-configured HTTP upstream through the kernel's egress route,
# written `http:<upstream>` (ADR-043). The kernel adds the upstream's bound key.
HttpGrant = Annotated[str, Field(strict=True, pattern=r"^http:[a-z][a-z0-9-]{0,31}$")]

# A kernel right, the name of an installed operation (ADR-023), a harness grant, a record
# grant, a mail grant or an approve grant. Installed names are checked against the live
# registry at provisioning, admission and dispatch; harness grants against the installed
# harnesses.
Grant = (
    Right
    | OperationName
    | HarnessGrant
    | RecordGrant
    | MailGrant
    | ApproveGrant
    | RepoGrant
    | HttpGrant
    | BoardGrant
    | ClaimsGrant
    | ObjectiveGrant
)
RepoAlias = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,63}$")]


RIGHTS: tuple[Right, ...] = (
    "objects.read",
    "objects.write",
    "tasks.inspect",
    "tasks.cancel",
    "tasks.resume",
    "events.read",
    "tasks.submit",
)


# The request ID prefix of the cancels that disabling a supervisor records (the kill
# switch, ADR-034 amendment); claim follow-ups wake holders those cancels interrupted.
DISABLED_REQUEST_PREFIX = "disabled."


_clock_lock = threading.Lock()
_latest = datetime.min.replace(tzinfo=UTC)


def _wall_clock() -> datetime:
    return datetime.now(UTC)


def now() -> datetime:
    """The wall clock, never earlier than any time this process already read.

    A task is stamped with the time of its last write and a worker must not predate it, so
    a clock that steps backwards must not make a live worker look stale.
    """
    global _latest
    with _clock_lock:
        _latest = max(_latest, _wall_clock())
        return _latest


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Wire(Record):
    schema_version: Literal["0.2"] = "0.2"


# Canonical (RFC 8785) size of one task request: the host default and the largest value a
# host owner may configure (`max_task_request_bytes`). Admission and trigger installation
# enforce the configured value; models enforce only the absolute ceiling.
DEFAULT_MAX_TASK_REQUEST_BYTES = 16384
MAX_TASK_REQUEST_BYTES = 1048576


def request_size(request: "TaskRequest") -> int:
    return len(rfc8785.dumps(request.model_dump(mode="json")))


class TaskRequest(Wire):
    request_id: Identifier
    agent_id: Identifier
    namespace: Identifier
    objective: Annotated[str, Field(strict=True, min_length=1, max_length=1024)]
    payload: dict[str, JsonValue]
    grants: Annotated[tuple[Grant, ...], Field(min_length=1, max_length=7)] = RIGHTS
    timeout_seconds: Annotated[int, Field(strict=True, ge=5, le=3600)] = 300
    wait_for_event: Annotated[bool, Field(strict=True)] = False
    parent_task_id: Identifier | None = None

    @model_validator(mode="after")
    def bounded(self) -> Self:
        try:
            encoded = rfc8785.dumps(self.model_dump(mode="json"))
        except (ValueError, TypeError) as error:
            raise ValueError("Payload is outside the supported RFC 8785 domain") from error
        if len(encoded) > MAX_TASK_REQUEST_BYTES:
            raise ValueError("Request is too large")
        if len(set(self.grants)) != len(self.grants):
            raise ValueError("Request repeats a grant")
        if not {"objects.read", "objects.write"} <= set(self.grants):
            raise ValueError("The installed deterministic runtime requires object read and write")
        return self

    def digest(self, principal: str) -> str:
        return sha256(
            rfc8785.dumps({"principal": principal, "request": self.model_dump(mode="json")})
        ).hexdigest()


class BaseHostTaskRequest(TaskRequest):
    operation: Literal["host.sha256", "host.copy"]
    grants: Annotated[tuple[Right, ...], Field(min_length=1, max_length=9)]
    wait_for_event: Literal[False] = False
    timeout_seconds: Annotated[int, Field(strict=True, ge=30, le=3600)] = 300

    @model_validator(mode="after")
    def host_grant(self) -> Self:
        if self.operation not in self.grants:
            raise ValueError("Installed host operation requires an explicit grant")
        return self


class HostTaskRequest(BaseHostTaskRequest):
    parent_task_id: None = None


class HostObjectTaskRequest(HostTaskRequest):
    input_object: ObjectVersion
    # Inline and stored input cannot be combined or silently override each other.
    payload: Annotated[dict[str, JsonValue], Field(max_length=0)] = Field(default_factory=dict)


class ChildWork(Record):
    agent_id: Identifier
    operation: Literal["host.sha256", "host.copy"]
    payload: dict[str, JsonValue]


class DelegationTaskRequest(TaskRequest):
    children: Annotated[tuple[ChildWork, ...], Field(min_length=1, max_length=4)]
    payload: Annotated[dict[str, JsonValue], Field(max_length=0)] = Field(default_factory=dict)
    grants: Annotated[tuple[Right, ...], Field(min_length=1, max_length=10)]
    parent_task_id: None = None
    wait_for_event: Literal[False] = False
    timeout_seconds: Annotated[int, Field(strict=True, ge=120, le=3600)] = 600
    tool_milliseconds: Annotated[int, Field(strict=True, ge=0, le=40000)] = 20000
    output_bytes: Annotated[int, Field(strict=True, ge=0, le=294912)] = 163840
    concurrent_children: Annotated[int, Field(strict=True, ge=1, le=4)] = 2
    minimum_success: Annotated[int, Field(strict=True, ge=1, le=4)] = 1

    @model_validator(mode="after")
    def delegation_grants(self) -> Self:
        required = {
            "tasks.delegate",
            "tasks.submit",
            "tasks.inspect",
            "tasks.cancel",
            "events.read",
            *(child.operation for child in self.children),
        }
        if not required <= set(self.grants) or self.minimum_success > len(self.children):
            raise ValueError("Delegation needs explicit grants and an attainable objective")
        if any(child.agent_id == self.agent_id for child in self.children):
            raise ValueError("Coordinator and peer must be distinct logical agents")
        return self


class OperationTaskRequest(TaskRequest):
    """One invocation of an installed operation; arguments are checked at admission."""

    operation: OperationName
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # Shared by every invocation that may repeat the same effect, e.g. one scheduled slot.
    # Defaults to the task itself.
    idempotency_context: Identifier | None = None
    # The scheduled slot this task serves, in its trigger's timezone; set by the trigger.
    slot_time: AwareDatetime | None = None
    payload: Annotated[dict[str, JsonValue], Field(max_length=0)] = Field(default_factory=dict)
    grants: Annotated[tuple[Grant, ...], Field(min_length=1, max_length=16)]
    parent_task_id: None = None
    wait_for_event: Literal[False] = False

    @model_validator(mode="after")
    def operation_grant(self) -> Self:
        if self.operation in APPROVAL_OPERATIONS:
            raise ValueError("approvals.decide runs only as an agent-run tool call")
        if self.operation in RECORD_OPERATIONS:
            if not any(g.startswith(RECORD_GRANT_PREFIX) for g in self.grants):
                raise ValueError("Record operations require a record:<collection>/<action> grant")
        elif self.operation in BOARD_OPERATIONS:
            if not any(g.startswith(BOARD_GRANT_PREFIX) for g in self.grants):
                raise ValueError("Board operations require a board:<action> grant")
        elif self.operation in CLAIMS_OPERATIONS:
            if not any(g.startswith(CLAIMS_GRANT_PREFIX) for g in self.grants):
                raise ValueError("Claims operations require a claims:<action> grant")
        elif self.operation in OBJECTIVE_OPERATIONS:
            if not any(g.startswith(OBJECTIVE_GRANT_PREFIX) for g in self.grants):
                raise ValueError("Objective operations require an objectives:<action> grant")
        elif self.operation not in self.grants:
            raise ValueError("Installed operation requires an explicit grant")
        return self


# RFC 6901 pointer into a call's arguments, as in ADR-026 scopes.
ArgumentPointer = Annotated[
    str, Field(strict=True, max_length=256, pattern=r"^(/([^~/]|~[01])*)+$")
]
# Exact argument values a counted call must have: pointer -> value (ADR-029 amendment).
ArgumentMatch = Annotated[dict[ArgumentPointer, JsonValue], Field(min_length=1, max_length=8)]


def omit_unset(document: Any, *keys: str) -> Any:
    """Leave amendment fields out of a dump when unset, so older digests do not change."""
    if isinstance(document, dict):
        for key in keys:
            if key in document and document[key] is None:
                del document[key]
    return document


def same_value(actual: object, expected: object) -> bool:
    """JSON equality with types kept apart: a boolean equals only a boolean (Python's
    `1 == True` is not JSON's), numbers compare numerically, containers member by member."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            same_value(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            same_value(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def matches(match: Mapping[str, Any] | None, arguments: object) -> bool:
    """Whether a call's arguments have the exact values an expectation names (RFC 6901),
    compared as JSON values (`same_value`)."""
    if not match:
        return True
    if not isinstance(arguments, dict):
        return False
    for pointer, expected in match.items():
        try:
            if not same_value(jsonpointer.resolve_pointer(arguments, pointer), expected):
                return False
        except jsonpointer.JsonPointerException:
            return False
    return True


def describe_match(match: dict[str, JsonValue] | None) -> str:
    if not match:
        return ""
    pairs = ", ".join(f"{k} = {json.dumps(v, sort_keys=True)}" for k, v in sorted(match.items()))
    return f" with {pairs}"


class Expectation(Record):
    """A completion condition on a run's successful calls of one operation (ADR-029).

    `match` (ADR-029 amendment, 2026-11-16) counts only calls whose arguments have these
    exact values, for example `{"/to/instance": "team.lead.0"}`.
    """

    operation: OperationName
    min_calls: Annotated[int, Field(strict=True, ge=0, le=100)] = 1
    max_calls: Annotated[int, Field(strict=True, ge=0, le=100)] | None = None
    match: ArgumentMatch | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.max_calls is not None and self.max_calls < self.min_calls:
            raise ValueError("max_calls must not be below min_calls")
        return self

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> Any:
        return omit_unset(handler(self), "match")

    def operations(self) -> tuple[str, ...]:
        return (self.operation,)

    def describe(self) -> str:
        bound = (
            f"exactly {self.min_calls}"
            if self.max_calls == self.min_calls
            else f"at least {self.min_calls}"
            + (f" and at most {self.max_calls}" if self.max_calls is not None else "")
        )
        return f"{bound} successful call(s) of {self.operation.replace('.', '-')}" + (
            describe_match(self.match)
        )


class AnyOfExpectation(Record):
    """Alternatives (ADR-029 amendment, 2026-11-16): met when at least one is met, for
    example a pull request opened, or a message sent to the team lead."""

    any_of: Annotated[tuple[Expectation, ...], Field(min_length=2, max_length=8)]

    def operations(self) -> tuple[str, ...]:
        return tuple(e.operation for e in self.any_of)

    def describe(self) -> str:
        return "one of: " + "; or ".join(e.describe() for e in self.any_of)


ExpectEntry = Expectation | AnyOfExpectation


# Context budgets (ADR-031 as amended by ADR-034 decision 5.2).
DEFAULT_CONTEXT_BYTES = 24576
MAX_CONTEXT_BYTES = 65536
MAX_CONTEXT_ENTRIES = 8


class ContextCall(Record):
    """A read-only operation whose output an agent run receives before its session."""

    operation: OperationName
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # This block's byte budget; the source's default when omitted (ADR-034 decision 5.1).
    max_bytes: Annotated[int, Field(strict=True, ge=256, le=MAX_CONTEXT_BYTES)] | None = None


class InboundEvent(Record):
    """The CloudEvents 1.0 event that started an event-triggered run (ADR-035).

    Set by the trigger, never by its template. The run receives it as untrusted data.
    """

    id: Annotated[str, Field(strict=True, min_length=1, max_length=256)]
    source: Annotated[str, Field(strict=True, min_length=1, max_length=512)]
    type: Annotated[str, Field(strict=True, min_length=1, max_length=256)]
    subject: Annotated[str, Field(strict=True, max_length=512)] | None = None
    time: Annotated[str, Field(strict=True, max_length=64)] | None = None
    data: JsonValue = None


class RunWorkspace(Record):
    """The run's own checkout (ADR-037 amendment 2026-11-24): the session gets these
    repositories cloned from the host's read-only sources, built-in edit and shell tools in
    them, and an upload route for handing a change bundle to operations. Each alias needs
    the run's `repo:<alias>` grant."""

    repositories: Annotated[tuple[RepoAlias, ...], Field(min_length=1, max_length=4)]


class AgentRunRequest(TaskRequest):
    """One bounded agent session whose only tools are installed operations (ADR-027)."""

    instructions: Annotated[str, Field(strict=True, min_length=1, max_length=65536)]
    operations: Annotated[tuple[OperationName, ...], Field(min_length=1, max_length=32)]
    payload: Annotated[dict[str, JsonValue], Field(max_length=0)] = Field(default_factory=dict)
    grants: Annotated[tuple[Grant, ...], Field(min_length=1, max_length=48)]
    parent_task_id: None = None
    wait_for_event: Literal[False] = False
    timeout_seconds: Annotated[int, Field(strict=True, ge=60, le=3600)] = 1800
    # Effects in this run share one idempotency context, e.g. a scheduled slot.
    idempotency_context: Identifier | None = None
    # The scheduled slot this run serves, in its trigger's timezone; set by the trigger.
    slot_time: AwareDatetime | None = None
    max_attempts: Annotated[int, Field(strict=True, ge=1, le=3)] = 2
    attempt_timeout_seconds: Annotated[int, Field(strict=True, ge=30, le=3600)] = 900
    max_turns: Annotated[int, Field(strict=True, ge=1, le=200)] = 40
    max_tool_calls: Annotated[int, Field(strict=True, ge=1, le=500)] = 100
    max_cost_usd: Annotated[float, Field(strict=True, gt=0, le=50)] = 2.0
    # The run succeeds only when every expectation holds over its successful calls.
    expect: Annotated[tuple[ExpectEntry, ...], Field(max_length=16)] = ()
    # Read-only operations invoked before each attempt's session; outputs go into the prompt.
    context: Annotated[tuple[ContextCall, ...], Field(max_length=MAX_CONTEXT_ENTRIES)] = ()
    # All context blocks together; blocks beyond it are trimmed (ADR-034 decision 5.2).
    context_max_bytes: Annotated[int, Field(strict=True, ge=1024, le=MAX_CONTEXT_BYTES)] = (
        DEFAULT_CONTEXT_BYTES
    )
    # The harness and model to run (ADR-033); defaults come from the host's registry.
    harness: HarnessID | None = None
    model: ModelID | None = None
    # The inbound event this run serves; set by an event trigger (ADR-035).
    trigger_event: InboundEvent | None = None
    # Approval waits (ADR-036 slice 4): how many approval requests the run may make (4 when
    # unset), and seconds added to the deadline at admission so a wait fits (0 when unset).
    # Unset fields are left out of the request's dump, so its digest is unchanged.
    max_approval_waits: Annotated[int, Field(strict=True, ge=1, le=16)] | None = None
    approval_wait_seconds: Annotated[int, Field(strict=True, ge=0, le=MAX_APPROVAL_WAIT)] | None = (
        None
    )
    # The run's own checkout and built-in tools (ADR-037 amendment 2026-11-24); unset keeps
    # the session tool-less and the request's digest unchanged.
    workspace: RunWorkspace | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_approval_fields(self, handler: SerializerFunctionWrapHandler) -> Any:
        document = handler(self)
        if isinstance(document, dict):
            for key in ("max_approval_waits", "approval_wait_seconds", "workspace"):
                if document.get(key, 0) is None:
                    del document[key]
        return document

    @property
    def approval_waits(self) -> int:
        return self.max_approval_waits or DEFAULT_APPROVAL_WAITS

    @model_validator(mode="after")
    def run_grants(self) -> Self:
        if len(set(self.operations)) != len(self.operations):
            raise ValueError("Operations must be distinct")
        if any(o not in self.operations for e in self.expect for o in e.operations()):
            raise ValueError("Expectations must name exposed operations")
        # Built-in record operations are authorized per call by record grants (ADR-034),
        # `approvals.decide` by approve grants (ADR-036).
        named = {o for o in self.operations if o not in BUILTIN_OPERATIONS}
        if not {"models.invoke", *named} <= set(self.grants):
            raise ValueError("Agent runs need model invocation and every exposed operation")
        if any(c.operation in APPROVAL_OPERATIONS for c in self.context):
            raise ValueError("approvals.decide cannot be a context operation")
        context = {
            c.operation
            for c in self.context
            if c.operation not in RECORD_OPERATIONS | BOARD_OPERATIONS
        }
        if not context <= set(self.grants):
            raise ValueError("Context operations must be granted")
        if self.workspace is not None and not {
            f"repo:{alias}" for alias in self.workspace.repositories
        } <= set(self.grants):
            raise ValueError("A workspace repository needs the run's repo:<alias> grant")
        return self

    def digest(self, principal: str) -> str:
        """As before the context budgets existed when they are left at their defaults."""
        document = self.model_dump(mode="json")
        if document.get("context_max_bytes") == DEFAULT_CONTEXT_BYTES:
            document.pop("context_max_bytes")
        for call in document.get("context", ()):
            if call.get("max_bytes") is None:
                call.pop("max_bytes", None)
        return sha256(rfc8785.dumps({"principal": principal, "request": document})).hexdigest()


class TaskView(Wire):
    task: Task
    supervisor_id: Identifier
    agent_id: Identifier
    runtime_principal_id: Identifier
    namespace: Identifier
    grants: tuple[Grant, ...]
    request_digest: str
    digest_format: Literal["sha256-rfc8785-v1"] = "sha256-rfc8785-v1"
    # What a waiting task waits for, from the service tables: {"approval": request_id}.
    waiting_for: dict[str, str] | None = None


class Signal(Wire):
    request_id: Identifier


class ErrorBody(Wire):
    code: str
    message: str


class OIDCConfig(Record):
    issuer: str
    audience: str = "cardea-kernel"
    client_id: str
    client_secret_file: Path
    # Explicit loopback-only exception for a disposable development provider.
    allow_loopback_http: bool = False


class ModelPrice(Record):
    """USD per million tokens, used to meter harnesses that cannot report cost and the model
    proxy's calls (ADR-043). Cache prices default to the provider's usual ratios of the input
    price: a cache read costs a tenth, a cache write a quarter more."""

    input_usd_per_mtok: Annotated[float, Field(ge=0, le=1000)]
    output_usd_per_mtok: Annotated[float, Field(ge=0, le=1000)]
    cache_read_usd_per_mtok: Annotated[float, Field(ge=0, le=1000)] | None = None
    cache_write_usd_per_mtok: Annotated[float, Field(ge=0, le=1000)] | None = None

    @property
    def cache_read(self) -> float:
        read = self.cache_read_usd_per_mtok
        return self.input_usd_per_mtok * 0.1 if read is None else read

    @property
    def cache_write(self) -> float:
        write = self.cache_write_usd_per_mtok
        return self.input_usd_per_mtok * 1.25 if write is None else write


class AgentSessionConfig(Record):
    """Host-owner selection of the agent runtime for agent runs (ADR-027)."""

    runtime: Literal["claude-agent-sdk"] = "claude-agent-sdk"
    model: Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None = None
    # Exactly one private credential source: an API key or a subscription OAuth token.
    api_key_file: Path | None = None
    oauth_token_file: Path | None = None
    concurrent_sessions: Annotated[int, Field(strict=True, ge=1, le=8)] = 1
    # Run each session in a confined worker under this host-owner profile (ADR-028). The
    # profile holds the credential, so the service is given none.
    confined_profile: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")] | None = None
    confined_worker: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")] | None = None
    # A run with a workspace runs under this profile and worker instead (ADR-042): one sized
    # to run the repository's own checks, with a private loopback and a package registry.
    workspace_profile: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")] | None = None
    workspace_worker: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")] | None = None
    # The session reaches the model through the kernel's proxy (ADR-043), which meters its
    # calls at `price`. With `oauth_token_file`, or a profile that loads a token, the session
    # keeps its own subscription token and the proxy passes it through; with neither, the
    # session holds no key and `credentials` binds an API key the proxy adds.
    model_proxy: Annotated[bool, Field(strict=True)] = False
    price: ModelPrice | None = None
    # The effort level `model` runs at; None keeps the model's default.
    effort: Effort | None = None

    @model_validator(mode="after")
    def credential_source(self) -> Self:
        if self.effort is not None and self.model is None:
            raise ValueError("An effort level needs the model it applies to")
        if (self.confined_profile is None) != (self.confined_worker is None):
            raise ValueError("A confined session names both a profile and a worker")
        if (self.workspace_profile is None) != (self.workspace_worker is None) or (
            self.workspace_profile is not None and self.confined_profile is None
        ):
            raise ValueError("A confined session's workspace names both a profile and a worker")
        if self.model_proxy:
            if self.api_key_file is not None:
                raise ValueError("A model_proxy session's API key is a binding in `credentials`")
            if self.model is None or self.price is None:
                raise ValueError("A model_proxy session needs its model and that model's price")
            return self
        if self.price is not None:
            raise ValueError("price is only for a model_proxy session")
        if self.confined_profile is not None:
            if self.api_key_file is not None or self.oauth_token_file is not None:
                raise ValueError("A confined session's credential belongs to its profile")
            return self
        if (self.api_key_file is None) == (self.oauth_token_file is None):
            raise ValueError("Select exactly one private API key or OAuth token file")
        return self


class NetworkListener(Record):
    """Optional TLS 1.3 listener for remote clients (ADR-025); there is no plaintext option.

    Transport only: the bearer credential remains the sole identity proof. A client
    certificate (when `client_ca_file` is set) and the peer address confer nothing.
    """

    host: Annotated[str, Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.:-]+$")]
    port: Annotated[int, Field(strict=True, ge=1, le=65535)]
    certificate_file: Path
    key_file: Path
    # Optional mutual TLS: refuse connections without a certificate chaining to this CA.
    client_ca_file: Path | None = None


class AttemptLogging(Record):
    """Observability of agent-run attempts: heartbeat, harness output bounds, log files."""

    # Seconds between "attempt still running" lines per active attempt; 0 turns them off.
    heartbeat_seconds: Annotated[int, Field(strict=True, ge=0, le=3600)] = 60
    # Harness stderr (and SDK diagnostics): bytes kept per line, and logged per attempt.
    output_line_bytes: Annotated[int, Field(strict=True, ge=256, le=65536)] = 2048
    output_max_bytes: Annotated[int, Field(strict=True, ge=0, le=16777216)] = 262144
    # Also write each attempt's records to <data_dir>/attempt-logs/<task_id>-<attempt>.log,
    # keeping the newest `files_retained` files.
    files: Annotated[bool, Field(strict=True)] = False
    files_retained: Annotated[int, Field(strict=True, ge=1, le=100000)] = 200


class AgentTools(Record):
    """How an agent run's harness may use its per-attempt tool endpoint (ADR-027)."""

    # Seconds the harness's MCP client waits for one tool call before giving up. None
    # derives it per attempt: the slowest exposed operation's worst case (its timeout plus
    # any worker-slot queue allowance, within the lease) plus a settle margin, capped at
    # the attempt's remaining time. Never the client's own default (about a minute).
    tool_timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=86400)] | None = None
    # Tool calls of one attempt that may be in flight (admitted, waiting or running) at
    # once; another call is refused before admission with the retryable `tool_busy`.
    max_concurrent_tool_calls: Annotated[int, Field(strict=True, ge=1, le=64)] = 4


class EventTriggers(Record):
    """Inbound event intake for event triggers (ADR-035)."""

    # Largest accepted event body: the whole signed CloudEvent, data included. The
    # listener's `max_request_bytes` and `max_task_request_bytes` still apply on top.
    max_event_bytes: Annotated[int, Field(strict=True, ge=1024, le=262144)] = 8192
    # Largest accepted distance between a signature's timestamp and the kernel clock.
    timestamp_tolerance_seconds: Annotated[int, Field(strict=True, ge=1, le=300)] = 300


class ReceiptExport(Record):
    """Settled receipts exported as OpenTelemetry spans for non-blocking judges (ADR-041).

    Off unless configured. Export never blocks or changes a call: it reads the kernel's own
    `operation.transitioned` events after they commit and sends them over OTLP/HTTP.
    """

    # OTLP/HTTP traces URL, for example a self-hosted MLflow server's `.../v1/traces`.
    # `https`, or `http` to a loopback address only.
    endpoint: Annotated[str, Field(min_length=8, max_length=2048)]
    # Plain request headers, such as `x-mlflow-experiment-id`. Credentials never go here.
    headers: Annotated[
        dict[
            Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")],
            Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[\x20-\x7e]+$")],
        ],
        Field(max_length=8),
    ] = Field(default_factory=dict)
    # Private file (0600, the service's) holding the whole `Authorization` header value.
    authorization_file: Path | None = None
    # Include each call's arguments and result (`gen_ai.tool.call.arguments|result`), and
    # the run's objective, each capped at `content_bytes`. Off: metadata only.
    include_content: Annotated[bool, Field(strict=True)] = False
    content_bytes: Annotated[int, Field(strict=True, ge=256, le=16384)] = 4096
    # Also set every `cardea.*` dimension as a root-span `mlflow.traceTag.<key>` attribute,
    # which MLflow turns into a filterable trace tag.
    mlflow_trace_tags: Annotated[bool, Field(strict=True)] = False
    # Receipts sent per tick, and the OTLP request timeout.
    batch: Annotated[int, Field(strict=True, ge=1, le=1000)] = 200
    timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 5.0

    @model_validator(mode="after")
    def safe_endpoint(self) -> Self:
        parsed = urlsplit(self.endpoint)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("receipt_export.endpoint takes no credentials, query or fragment")
        loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("receipt_export.endpoint must be https, or http to loopback")
        if any(name.lower() == "authorization" for name in self.headers):
            raise ValueError("Put the Authorization value in receipt_export.authorization_file")
        return self


class CommandRule(Record):
    """A host-owner rule that flags command records (ADR-042). It never blocks anything.

    A record whose tool matches `tool` (any tool when unset) and whose input text matches
    `pattern` gets `name` among its flags. The input is what the record holds: the command
    for `Bash`, the path for file tools, compact JSON for the others, at most 2 KiB, with
    credential-shaped text already replaced. Patterns come from the host owner and are
    searched in text the agent controls, so keep them simple.
    """

    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
    tool: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    # Python `re`, searched (not anchored) in the input text.
    pattern: Annotated[str, Field(min_length=1, max_length=512)]

    @model_validator(mode="after")
    def compiles(self) -> Self:
        if self.name == OVERSIZED_FLAG:
            raise ValueError(f"command rule name {OVERSIZED_FLAG!r} is reserved")
        try:
            re.compile(self.pattern)
        except re.error as error:
            raise ValueError(f"command rule {self.name!r}: pattern does not compile") from error
        return self


class ContentGateConfig(Record):
    """Host-owner configuration of the gate. Every file is private (0600, the service's)."""

    # The pinned Gitleaks binary (packaging/fetch_gitleaks.py) and its SHA-256.
    gitleaks_binary: Path
    gitleaks_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    # A Gitleaks TOML configuration; Gitleaks's built-in rules when omitted.
    gitleaks_config: Path | None = None
    # One term per line, case-insensitive; `re:<pattern>` for a regular expression;
    # blank lines and `#` comments are ignored.
    denylist_file: Path | None = None
    # A refusal also mails the run's supervisor (ADR-037 open question 5).
    notify_supervisor: bool = True
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=300)] = 30

    @model_validator(mode="after")
    def absolute(self) -> Self:
        for path in (self.gitleaks_binary, self.gitleaks_config, self.denylist_file):
            if path is not None and not path.is_absolute():
                raise ValueError("Content gate paths must be absolute")
        return self


# A name in the credential configuration (ADR-043): a secret, or an egress upstream.
SecretName = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,31}$")]
# What a bound secret is for. `vcs:review` falls back to `vcs`; `http:<upstream>` names one
# egress upstream; `tool:<name>` is the credential a host-file tool server names (ADR-047).
Purpose = Annotated[
    str,
    Field(
        strict=True,
        pattern=r"^(model:anthropic|vcs|vcs:review|email|http:[a-z][a-z0-9-]{0,31}|tool:[a-z][a-z0-9-]{0,63})$",
    ),
]
# The principals a binding can select, most specific first (ADR-043 decision 2).
SELECTORS = ("agent", "pool", "group", "supervisor", "namespace", "default")


def _secure_url(value: str, what: str) -> str:
    """`https`, or `http` to a loopback address only (a disposable fake in tests)."""
    parsed = urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{what} takes no credentials, query or fragment")
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if not parsed.hostname or (
        parsed.scheme != "https" and not (parsed.scheme == "http" and loopback)
    ):
        raise ValueError(f"{what} must be https, or http to loopback")
    return value


SUBSCRIPTION_REFUSED = (
    "Secret {name} is a subscription (OAuth) token. Anthropic's terms say a service may not "
    "collect, store or intermediate Claude.ai credentials or session tokens "
    "(https://code.claude.com/docs/en/legal-and-compliance), so the kernel never reads or "
    "injects one. A session keeps its own subscription token (the harness's `oauth_token` "
    "credential, or the one its profile loads) and, with `model_proxy`, runs in pass-through "
    "mode: bind only API keys here"
)


class FileSecret(Record):
    """An API key or token in a private file the kernel reads (`private_file`): for the model
    proxy, the egress route and in-process operations. Worker code never receives it. A
    subscription (OAuth) token is never one of these (`SUBSCRIPTION_REFUSED`)."""

    file: Path
    kind: Literal["api_key"] = "api_key"

    @model_validator(mode="after")
    def absolute(self) -> Self:
        if not self.file.is_absolute():
            raise ValueError("A secret file path must be absolute")
        return self


class WorkerSecret(Record):
    """A credential a worker profile loads (`$CARDEA_CREDENTIALS/<name>`), by name only: the
    kernel never reads it, and passes the name to the operation's worker."""

    name: SecretName


class CredentialBinding(Record):
    """One secret for one purpose, for the principals its single selector names.

    A `pool` or `group` selector must also name the `namespace` the group lives in, because
    group names are only unique within a namespace; `agent` and `supervisor` name global
    principals, and `namespace` alone selects everyone in one."""

    purpose: Purpose
    secret: SecretName
    # Exactly one selector (ADR-043 decision 1). `pool` is `<group>.<pool>`.
    agent: Identifier | None = None
    pool: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,39}\.[a-z][a-z0-9-]{0,31}$")] | None = (
        None
    )
    group: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")] | None = None
    supervisor: Identifier | None = None
    namespace: Identifier | None = None
    default: Literal[True] | None = None

    @model_validator(mode="after")
    def one_selector(self) -> Self:
        named = [n for n in ("agent", "pool", "group", "supervisor", "default") if getattr(self, n)]
        if len(named) > 1 or (not named and self.namespace is None):
            raise ValueError(f"A binding has exactly one selector of {', '.join(SELECTORS)}")
        if named and named[0] in {"pool", "group"} and self.namespace is None:
            raise ValueError(
                f"A {named[0]} binding names its namespace too: a group's name is unique only "
                "within one"
            )
        if named and named[0] not in {"pool", "group"} and self.namespace is not None:
            raise ValueError(f"A {named[0]} binding takes no namespace")
        return self

    @property
    def selector(self) -> tuple[str, str | bool]:
        """What the binding selects: its kind and value, a group or pool within a namespace
        written `<namespace>/<name>`."""
        for name in ("agent", "pool", "group"):
            if (value := getattr(self, name)) is not None:
                return (name, f"{self.namespace}/{value}") if name != "agent" else (name, value)
        if self.supervisor is not None:
            return "supervisor", self.supervisor
        if self.namespace is not None:
            return "namespace", self.namespace
        return "default", True


class CredentialsConfig(Record):
    """Named secrets and the bindings that choose one per call (ADR-043).

    Everything here is host-owner configuration. A secret is a file outside worker reach or
    the name of a credential a worker profile loads; a binding chooses which secret pays for
    a call the caller is already allowed to make, and never grants anything. A subscription
    (OAuth) token is not a secret here: the session keeps its own (`SUBSCRIPTION_REFUSED`).
    """

    secrets: Annotated[dict[SecretName, FileSecret | WorkerSecret], Field(max_length=64)] = Field(
        default_factory=dict
    )
    bindings: Annotated[tuple[CredentialBinding, ...], Field(max_length=256)] = ()
    # Where the model proxy forwards (decision 3).
    model_upstream: Annotated[str, Field(max_length=256)] = "https://api.anthropic.com"

    @model_validator(mode="before")
    @classmethod
    def no_subscription_tokens(cls, data: Any) -> Any:
        """Refuse a subscription token as a secret, whatever it is bound to, with the reason."""
        secrets = data.get("secrets") if isinstance(data, dict) else None
        for name, secret in (secrets or {}).items():
            if isinstance(secret, dict) and secret.get("kind") == "oauth_token":
                raise ValueError(SUBSCRIPTION_REFUSED.format(name=name))
        return data

    @model_validator(mode="after")
    def coherent(self) -> Self:
        _secure_url(self.model_upstream, "credentials.model_upstream")
        seen: set[tuple[str, str, str | bool]] = set()
        for binding in self.bindings:
            secret = self.secrets.get(binding.secret)
            if secret is None:
                raise ValueError(f"Binding names an unknown secret {binding.secret}")
            # The kernel reads a secret only for its own calls: the model proxy, the egress
            # route and in-process operations. A confined operation's worker reads its
            # profile's credential, so a `vcs` binding names one of those.
            worker = binding.purpose in {"vcs", "vcs:review"}
            if worker != isinstance(secret, WorkerSecret):
                raise ValueError(
                    f"Binding for {binding.purpose} needs a "
                    f"{'worker-profile credential (name)' if worker else 'kernel secret (file)'}"
                )
            key = (binding.purpose, *binding.selector)
            if key in seen:
                raise ValueError(f"Two bindings for {binding.purpose} select {binding.selector}")
            seen.add(key)
        return self


class EgressUpstream(Record):
    """One HTTP API the kernel calls for agents, adding the bound key (ADR-043 decision 6)."""

    base_url: Annotated[str, Field(max_length=512)]
    # The purpose whose binding supplies the key; `http:<name>` unless set.
    purpose: Annotated[str, Field(strict=True, pattern=r"^http:[a-z][a-z0-9-]{0,31}$")] | None = (
        None
    )
    # The header the key goes in, and its value; `{secret}` is replaced by the key.
    header: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,63}$")] = "Authorization"
    value: Annotated[str, Field(min_length=8, max_length=256, pattern=r"^[\x20-\x7e]+$")] = (
        "Bearer {secret}"
    )
    methods: Annotated[
        tuple[Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], ...], Field(min_length=1)
    ] = ("GET", "HEAD")
    # Path prefixes a request may use, matched on whole segments.
    paths: Annotated[
        tuple[Annotated[str, Field(pattern=r"^/[A-Za-z0-9._~!$&'()*+,;=:@/-]*$")], ...],
        Field(min_length=1, max_length=32),
    ] = ("/",)
    max_request_bytes: Annotated[int, Field(strict=True, ge=0, le=16777216)] = 1048576
    max_response_bytes: Annotated[int, Field(strict=True, ge=1, le=67108864)] = 8388608
    timeout_seconds: Annotated[float, Field(gt=0, le=300)] = 30.0

    @model_validator(mode="after")
    def safe(self) -> Self:
        _secure_url(self.base_url, "egress upstream base_url")
        if self.value.count("{secret}") != 1:
            raise ValueError("An egress header value holds {secret} exactly once")
        if self.header.lower() in {"host", "content-length", "transfer-encoding", "connection"}:
            raise ValueError(f"An egress upstream cannot set the {self.header} header")
        return self


class Egress(Record):
    """Host-owner HTTP upstreams the tool endpoint serves at `/http/<upstream>/...`."""

    upstreams: Annotated[dict[SecretName, EgressUpstream], Field(max_length=32)] = Field(
        default_factory=dict
    )


class ServiceConfig(Record):
    data_dir: Path
    spiffe_socket: str
    trust_domain: str
    audience: str = "cardea-kernel"
    runtime_spiffe_id: str
    oidc: OIDCConfig | None = None
    host_execution: Annotated[bool, Field(strict=True)] = False
    # Private directory of installed operation descriptors (ADR-023).
    operations_dir: Path | None = None
    agent_session: AgentSessionConfig | None = None
    # Root-owned registry of installed agent harnesses (ADR-033); replaces `agent_session`.
    harnesses_file: Path | None = None
    rpc_timeout: Annotated[float, Field(gt=0, le=10)] = 2.0
    # Off unless configured; the private Unix socket is always served (ADR-025).
    network: NetworkListener | None = None
    # Request-body cap for every listener. Responses stay capped at 256 KiB.
    max_request_bytes: Annotated[int, Field(strict=True, ge=4096, le=1048576)] = 32768
    # Bytes of each call's arguments and result the run view shows inline (as a preview, and
    # in full when they fit); larger values are paged from their own routes (ADR-029).
    run_preview_bytes: Annotated[int, Field(strict=True, ge=0, le=16384)] = 2048
    # Canonical size cap of one task request, checked at admission and trigger installation.
    max_task_request_bytes: Annotated[
        int, Field(strict=True, ge=4096, le=MAX_TASK_REQUEST_BYTES)
    ] = DEFAULT_MAX_TASK_REQUEST_BYTES
    # Service log level on stderr (journald under systemd); CARDEA_LOG_LEVEL overrides it.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    attempt_logging: AttemptLogging = AttemptLogging()
    agent_tools: AgentTools = AgentTools()
    event_triggers: EventTriggers = EventTriggers()
    # What may leave the host (ADR-037 decision 4); operations that send to a repository
    # host refuse every call while it is not configured.
    content_gate: ContentGateConfig | None = None
    # Settled receipts as OTel spans for non-blocking quality judges (ADR-041); off if unset.
    receipt_export: ReceiptExport | None = None
    # Flags on the records of a workspace session's tool calls (ADR-042); none by default.
    command_rules: Annotated[list[CommandRule], Field(max_length=64)] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_rule_names(self) -> Self:
        names = [rule.name for rule in self.command_rules]
        if len(names) != len(set(names)):
            raise ValueError("command_rules names must be unique")
        return self

    # Per-principal secrets and bindings (ADR-043); without them every call keeps choosing
    # its key the way it did before.
    credentials: CredentialsConfig | None = None
    # HTTP upstreams agents may call through the kernel, which adds the key (ADR-043).
    egress: Egress | None = None

    @model_validator(mode="after")
    def one_harness_source(self) -> Self:
        if self.agent_session is not None and self.harnesses_file is not None:
            raise ValueError("Configure agent_session or harnesses_file, not both")
        return self

    @model_validator(mode="after")
    def egress_has_bindable_upstreams(self) -> Self:
        upstreams = self.egress.upstreams if self.egress else {}
        wanted = {u.purpose or f"http:{name}" for name, u in upstreams.items()}
        for binding in self.credentials.bindings if self.credentials else ():
            if binding.purpose.startswith("http:") and binding.purpose not in wanted:
                raise ValueError(f"Binding for {binding.purpose} names no egress upstream")
        return self


class Principal(Record):
    principal_id: Identifier
    kind: Literal["human", "agent", "service"]
    disabled: Annotated[bool, Field(strict=True)] = False
    auth_kind: Literal["spiffe", "oidc"] | None = None
    issuer: str = ""
    subject: str = ""
    runtime_id: Identifier | None = None

    @model_validator(mode="after")
    def external(self) -> Self:
        if self.principal_id == "platform":
            raise ValueError("The platform identifier is reserved for policy")
        if self.auth_kind and (not self.issuer or not self.subject):
            raise ValueError("External identity requires exact issuer and subject")
        if self.kind == "agent" and not self.runtime_id:
            raise ValueError("Logical agents require an administratively assigned runtime")
        return self


class Permission(Record):
    principal_id: Identifier
    namespace: Identifier
    operation: Grant
    # Casbin modes this row installs: `allow` (may use), `delegate` (may grant to a task;
    # needs `allow`) and `approve` (may decide approval requests, ADR-036).
    allow: Annotated[bool, Field(strict=True)] = True
    delegate: Annotated[bool, Field(strict=True)] = False
    approve: Annotated[bool, Field(strict=True)] = False
    expires_at: Timestamp

    @model_validator(mode="after")
    def some_mode(self) -> Self:
        if self.delegate and not self.allow:
            raise ValueError("delegate requires allow")
        if not (self.allow or self.approve):
            raise ValueError("A permission needs allow or approve")
        return self

    @property
    def modes(self) -> tuple[str, ...]:
        return tuple(
            mode
            for mode, wanted in (
                ("allow", self.allow),
                ("delegate", self.delegate),
                ("approve", self.approve),
            )
            if wanted
        )


class ObjectPermission(Record):
    principal_id: Identifier
    object: ObjectVersion
    operation: Literal["objects.read"] = "objects.read"
    delegate: Annotated[bool, Field(strict=True)] = False
    expires_at: Timestamp


class HostBudget(Record):
    principal_id: Identifier
    namespace: Identifier
    tool_milliseconds: Annotated[int, Field(strict=True, ge=0, le=10**12)]
    output_bytes: Annotated[int, Field(strict=True, ge=0, le=10**12)]
    concurrent_operations: Annotated[int, Field(strict=True, ge=1, le=100)] = 4


# The slot request ID `<trigger_id>.<YYYYMMDDTHHMMSSZ>` must still be an Identifier (ADR-024).
TriggerID = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,110}$")]
TemplateKind = Literal["task", "host", "host-object", "operation", "delegation", "agent-run"]
TEMPLATES: dict[str, type[TaskRequest]] = {
    "task": TaskRequest,
    "host": HostTaskRequest,
    "host-object": HostObjectTaskRequest,
    "operation": OperationTaskRequest,
    "delegation": DelegationTaskRequest,
    "agent-run": AgentRunRequest,
}


# A CloudEvents context attribute name: lower-case letters and digits (CloudEvents 1.0).
EventAttribute = Annotated[str, Field(strict=True, pattern=r"^[a-z0-9]{1,20}$")]
EventText = Annotated[str, Field(strict=True, min_length=1, max_length=512)]
EventType = Annotated[str, Field(strict=True, min_length=1, max_length=256)]


class EventFilter(Record):
    """One CloudEvents Subscriptions API filter: `exact`, `prefix` or `suffix` on one
    context attribute. An event without that attribute does not match."""

    exact: dict[EventAttribute, EventText] | None = None
    prefix: dict[EventAttribute, EventText] | None = None
    suffix: dict[EventAttribute, EventText] | None = None

    @model_validator(mode="after")
    def one_dialect(self) -> Self:
        dialects = [d for d in (self.exact, self.prefix, self.suffix) if d is not None]
        if len(dialects) != 1 or len(dialects[0]) != 1:
            raise ValueError("A filter names one dialect with exactly one attribute")
        return self

    def matches(self, attributes: dict[str, str]) -> bool:
        for dialect, test in (
            (self.exact, str.__eq__),
            (self.prefix, str.startswith),
            (self.suffix, str.endswith),
        ):
            if dialect is not None:
                ((name, expected),) = dialect.items()
                value = attributes.get(name)
                return value is not None and bool(test(value, expected))
        return False


class EventMatch(Record):
    """Which signed inbound events start an event trigger's template (ADR-035)."""

    # The exact CloudEvents `source`, and the accepted `type` values.
    source: EventText
    types: Annotated[tuple[EventType, ...], Field(min_length=1, max_length=16)]
    # Every filter must match.
    filters: Annotated[tuple[EventFilter, ...], Field(max_length=8)] = ()
    signing: Literal["standard-webhooks"] = "standard-webhooks"
    # Host-owner private file of Standard Webhooks secrets (`whsec_...`), one per line.
    # Any of them verifies, so a secret is rotated without dropping deliveries.
    secret_file: Path

    @model_validator(mode="after")
    def absolute(self) -> Self:
        if not self.secret_file.is_absolute():
            raise ValueError("secret_file must be an absolute path")
        return self

    def matches(self, event: InboundEvent, attributes: dict[str, str]) -> bool:
        return (
            event.source == self.source
            and event.type in self.types
            and all(f.matches(attributes) for f in self.filters)
        )


class JournalMatch(Record):
    """Which kernel journal events of the trigger's own namespace start its template
    (ADR-034 decision 6): an internal ADR-035 source, `cardea://<namespace>`.

    The kernel is the sender, so there is no signature. Matching is ADR-035's: the exact
    `type`, every filter, and, when given, a `subject` among `subjects`. The `actor`
    attribute is the principal whose action produced the event; events whose actor is the
    template's own agent are ignored unless `include_own`, so a run cannot wake itself.
    """

    types: Annotated[tuple[EventType, ...], Field(min_length=1, max_length=16)]
    filters: Annotated[tuple[EventFilter, ...], Field(max_length=8)] = ()
    subjects: Annotated[tuple[EventText, ...], Field(max_length=8)] = ()
    include_own: Annotated[bool, Field(strict=True)] = False

    def matches(self, event: InboundEvent, attributes: dict[str, str], agent: str) -> bool:
        return (
            event.type in self.types
            and (not self.subjects or event.subject in self.subjects)
            and (self.include_own or attributes.get("actor") != agent)
            and all(f.matches(attributes) for f in self.filters)
        )


class TriggerSpec(Record):
    """An installed trigger. A time trigger admits one task per scheduled slot (ADR-024);
    an event trigger admits one task per matching inbound event (ADR-035); a journal
    trigger admits one per matching kernel journal event of its namespace (ADR-034)."""

    trigger_id: TriggerID
    supervisor_id: Identifier
    # Time triggers: five-field POSIX/Vixie cron, evaluated on the wall clock of `timezone`.
    schedule: Annotated[str, Field(strict=True, min_length=9, max_length=128)] | None = None
    timezone: Annotated[str, Field(strict=True, min_length=1, max_length=64)] | None = None
    misfire: Literal["skip", "run_once_late", "grace"] | None = None
    grace_seconds: Annotated[int, Field(strict=True, ge=60, le=86400)] | None = None
    # Event triggers: the inbound events that start the template, instead of a schedule.
    event: EventMatch | None = None
    # Journal triggers: kernel journal events of the template's namespace (ADR-034).
    journal: JournalMatch | None = None
    enabled: Annotated[bool, Field(strict=True)] = True
    template_kind: TemplateKind
    # A complete request of `template_kind` without `request_id`; validated at install and
    # again at every admission, because installed operations and policy can change.
    template: dict[str, JsonValue]

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.event is not None and self.journal is not None:
            raise ValueError("A trigger has one source: a schedule, inbound events or the journal")
        if self.event is None and self.journal is None:
            if self.schedule is None or self.timezone is None or self.misfire is None:
                raise ValueError("A time trigger needs schedule, timezone and misfire")
            validate_schedule(self.schedule, self.timezone)
            if (self.misfire == "grace") != (self.grace_seconds is not None):
                raise ValueError("grace_seconds is required for, and only for, the grace policy")
        else:
            if {self.schedule, self.timezone, self.misfire, self.grace_seconds} != {None}:
                raise ValueError("An event or journal trigger has no schedule")
            if self.template_kind != "agent-run":
                raise ValueError("Event triggers admit agent runs")
        # A null slot_time is accepted so a dumped request model can serve as a template.
        if {"request_id", "idempotency_context"} & set(self.template) or self.template.get(
            "slot_time"
        ):
            raise ValueError("The trigger assigns request and idempotency IDs per slot")
        if self.template.get("trigger_event") is not None:
            raise ValueError("The trigger assigns the inbound event")
        if self.template.get("parent_task_id") is not None:
            raise ValueError("Triggers admit root tasks only")
        self.request("validation.20000101T000000Z")
        return self

    @property
    def kind(self) -> Literal["time", "event", "journal"]:
        return "event" if self.event else "journal" if self.journal else "time"

    def request(
        self,
        request_id: str,
        slot_time: datetime | None = None,
        event: InboundEvent | None = None,
    ) -> TaskRequest:
        """The request for one slot or event; `request_id` is its identity,
        `<trigger_id>.<slot>` or `<trigger_id>.e<event digest>`.

        Operation effects in one slot or event share that identity as their idempotency
        context (ADR-026), so a retry cannot repeat a committed effect. `slot_time` is the
        scheduled instant, recorded on the wall clock of `timezone`; `event` is the inbound
        event an event trigger matched.
        """
        slot: dict[str, JsonValue] = {"request_id": request_id}
        if self.template_kind in {"operation", "agent-run"}:
            slot["idempotency_context"] = request_id
            if slot_time is not None and self.timezone is not None:
                slot["slot_time"] = slot_time.astimezone(ZoneInfo(self.timezone)).isoformat()
            if event is not None:
                slot["trigger_event"] = event.model_dump(mode="json")
        return TEMPLATES[self.template_kind].model_validate({**self.template, **slot})

    @property
    def namespace(self) -> str:
        return self.request("validation.20000101T000000Z").namespace


class Provisioning(Record):
    principals: Annotated[tuple[Principal, ...], Field(max_length=1000)]
    permissions: Annotated[tuple[Permission, ...], Field(max_length=10000)]
    platform: Annotated[tuple[Permission, ...], Field(max_length=10000)]
    object_permissions: Annotated[tuple[ObjectPermission, ...], Field(max_length=10000)] = ()
    object_platform: Annotated[tuple[ObjectPermission, ...], Field(max_length=10000)] = ()
    host_budgets: Annotated[tuple[HostBudget, ...], Field(max_length=1000)] = ()
    # The complete trigger set; a trigger absent from a later document is removed (ADR-024).
    triggers: Annotated[tuple[TriggerSpec, ...], Field(max_length=1000)] = ()
    # Host approval rules per namespace and operation (ADR-036); replaced as a whole.
    approvals: HostApprovals = HostApprovals()


# Agent groups (ADR-034 decision 1). A Kubernetes-shaped manifest: the kernel reuses the
# apiVersion/kind/metadata/spec/status shape and generation semantics, not an API server.
GroupName = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,39}$")]
PoolName = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,31}$")]
# Largest replicas per pool, pools per group, members per group and triggers per pool.
MAX_REPLICAS, MAX_POOLS, MAX_MEMBERS, MAX_POOL_TRIGGERS = 32, 16, 64, 8


class GroupMetadata(Record):
    name: GroupName
    namespace: Identifier
    # Server-assigned; accepted and ignored so a `GET` body can be applied again.
    generation: Annotated[int, Field(strict=True, ge=0)] | None = None
    created_at: Annotated[str, Field(max_length=64)] | None = None
    updated_at: Annotated[str, Field(max_length=64)] | None = None


class GroupSchedule(Record):
    """A time trigger of every member of a pool (ADR-024 semantics)."""

    cron: Annotated[str, Field(strict=True, min_length=9, max_length=128)]
    timezone: Annotated[str, Field(strict=True, min_length=1, max_length=64)]
    misfire: Literal["skip", "run_once_late", "grace"]
    grace_seconds: Annotated[int, Field(strict=True, ge=60, le=86400)] | None = None

    @model_validator(mode="after")
    def coherent(self) -> Self:
        validate_schedule(self.cron, self.timezone)
        if (self.misfire == "grace") != (self.grace_seconds is not None):
            raise ValueError("grace_seconds is required for, and only for, the grace policy")
        return self


class GroupEventMatch(Record):
    """Kernel-journal events that wake a member (ADR-034 decision 6, slice 7).

    Each member gets its own journal trigger. `source`, when given, must be the group's
    own journal `cardea://<namespace>`; inbound HTTP sources stay host-owned (ADR-035).
    In `subjects`, `$member`, `$pool` and `$group` stand for the member's principal ID,
    its pool address `<group>.<pool>` and its group, so one entry serves every replica.
    """

    types: Annotated[tuple[EventType, ...], Field(min_length=1, max_length=16)]
    source: EventText | None = None
    filters: Annotated[tuple[EventFilter, ...], Field(max_length=8)] = ()
    subjects: Annotated[tuple[EventText, ...], Field(max_length=8)] = ()
    include_own: Annotated[bool, Field(strict=True)] = False


class GroupTrigger(Record):
    # A named trigger's ID is `<member>.<name>`; an unnamed one's is `<member>.t<n>`, `n`
    # counting the unnamed triggers only. A trigger's kind is immutable, so a name keeps an
    # optional trigger's ID from shifting the others' when it comes and goes.
    name: Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9-]{0,23}$")] | None = None
    schedule: GroupSchedule | None = None
    event: GroupEventMatch | None = None

    @model_validator(mode="after")
    def one_kind(self) -> Self:
        # `t<n>` is reserved for unnamed triggers (the regex engine has no look-ahead).
        if self.name is not None and re.fullmatch(r"t[0-9]+", self.name):
            raise ValueError("A trigger name may not look like t<n>; those IDs are positional")
        if (self.schedule is None) == (self.event is None):
            raise ValueError("A group trigger has exactly one of schedule or event")
        return self


class RunBounds(Record):
    """A run template's bounds; `timeout_seconds` is per attempt, as in ADR-034's
    apply-time lease bound."""

    max_turns: Annotated[int, Field(strict=True, ge=1, le=200)] = 40
    max_tool_calls: Annotated[int, Field(strict=True, ge=1, le=500)] = 100
    max_cost_usd: Annotated[float, Field(strict=True, gt=0, le=50)] = 2.0
    attempts: Annotated[int, Field(strict=True, ge=1, le=3)] = 2
    timeout_seconds: Annotated[int, Field(strict=True, ge=30, le=3600)] = 900
    run_timeout_seconds: Annotated[int, Field(strict=True, ge=60, le=3600)] = 1800


class RunTemplate(Record):
    """A pool's ADR-027 agent-run template; the kernel fills in the member, namespace,
    grants and per-slot identity.

    In `instructions`, `$member`, `$pool` and `$group` stand for the member's principal ID,
    its pool address and its group, as in trigger subjects, so one template can tell each
    replica who it is (ADR-034 amendment, 2026-11-22).
    """

    objective: Annotated[str, Field(strict=True, min_length=1, max_length=1024)] | None = None
    instructions: Annotated[str, Field(strict=True, min_length=1, max_length=65536)]
    operations: Annotated[tuple[OperationName, ...], Field(min_length=1, max_length=32)]
    context: Annotated[tuple[ContextCall, ...], Field(max_length=MAX_CONTEXT_ENTRIES)] = ()
    # All context blocks together; blocks beyond it are trimmed (ADR-034 decision 5.2).
    context_max_bytes: Annotated[int, Field(strict=True, ge=1024, le=MAX_CONTEXT_BYTES)] = (
        DEFAULT_CONTEXT_BYTES
    )
    harness: HarnessID | None = None
    model: ModelID | None = None
    bounds: RunBounds = RunBounds()
    expect: Annotated[tuple[ExpectEntry, ...], Field(max_length=16)] = ()
    # The members' own checkout and built-in tools (ADR-037 amendment 2026-11-24).
    workspace: RunWorkspace | None = None


class GroupSpend(Record):
    """A spend account (ADR-034 decision 5.3): a ceiling per calendar day or ISO week on
    the wall clock of `timezone`, in USD metered from the runs' reported cost, in admitted
    runs (`runs`, amendment 2026-11-17), or both. A subscription-billed model reports an
    estimated cost, so a run count is the bound that does not depend on it."""

    usd: Annotated[float, Field(strict=True, gt=0, le=100000)] | None = None
    runs: Annotated[int, Field(strict=True, ge=1, le=100000)] | None = None
    window: Literal["day", "week"]
    timezone: Annotated[str, Field(strict=True, min_length=1, max_length=64)] = "UTC"

    @model_validator(mode="after")
    def known_zone(self) -> Self:
        zone(self.timezone)
        if self.usd is None and self.runs is None:
            raise ValueError("A spend account needs usd, runs or both")
        return self

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> Any:
        # An account applied before `runs` existed keeps its stored form and digest.
        return omit_unset(handler(self), "runs", "usd")


WindowCount = Annotated[int, Field(strict=True, ge=0, le=100000)]


class WindowAlternative(Record):
    """What one windowed count covers: successful calls of `operation` (for
    `records.transition`, optionally of one named `transition`; optionally only calls whose
    arguments `match`), bounded by `min` and/or `max`."""

    operation: OperationName
    transition: Identifier | None = None
    match: ArgumentMatch | None = None
    min: WindowCount | None = None
    max: WindowCount | None = None

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("A windowed expectation needs min, max or both")
        if self.min is not None and self.max is not None and self.max < self.min:
            raise ValueError("max must not be below min")
        if self.transition is not None and self.operation != "records.transition":
            raise ValueError("transition applies only to records.transition")
        return self

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> Any:
        return omit_unset(handler(self), "match")

    def describe(self) -> str:
        what = self.operation + (f" ({self.transition})" if self.transition else "")
        bounds = []
        if self.min is not None:
            bounds.append(f"at least {self.min}")
        if self.max is not None:
            bounds.append(f"at most {self.max}")
        return f"{' and '.join(bounds)} successful call(s) of {what}" + describe_match(self.match)


class WindowExpectation(Record):
    """A windowed pool expectation (ADR-034 decision 5.4): counts of the pool members'
    successful receipted calls in each day or ISO week, checked at window close; it never
    fails a run. Either one count (`operation`, `transition`, `match`, `min`, `max`) or
    `any_of` alternatives, met when at least one is (ADR-029 amendment, 2026-11-16)."""

    operation: OperationName | None = None
    transition: Identifier | None = None
    match: ArgumentMatch | None = None
    min: WindowCount | None = None
    max: WindowCount | None = None
    any_of: Annotated[tuple[WindowAlternative, ...], Field(min_length=2, max_length=8)] | None = (
        None
    )
    window: Literal["day", "week"]
    timezone: Annotated[str, Field(strict=True, min_length=1, max_length=64)] = "UTC"

    @model_validator(mode="after")
    def bounded(self) -> Self:
        zone(self.timezone)
        if self.any_of is not None:
            if any(
                v is not None
                for v in (self.operation, self.transition, self.match, self.min, self.max)
            ):
                raise ValueError("any_of replaces operation, transition, match, min and max")
            return self
        if self.operation is None:
            raise ValueError("A windowed expectation needs operation or any_of")
        self.alternatives()  # the single count's own checks
        return self

    @model_serializer(mode="wrap")
    def _dump(self, handler: SerializerFunctionWrapHandler) -> Any:
        return omit_unset(handler(self), "match", "any_of")

    def alternatives(self) -> tuple[WindowAlternative, ...]:
        if self.any_of is not None:
            return self.any_of
        assert self.operation is not None
        return (
            WindowAlternative(
                operation=self.operation,
                transition=self.transition,
                match=self.match,
                min=self.min,
                max=self.max,
            ),
        )

    def operations(self) -> tuple[str, ...]:
        return tuple(a.operation for a in self.alternatives())

    def describe(self) -> str:
        described = [a.describe() for a in self.alternatives()]
        return described[0] if len(described) == 1 else "one of: " + "; or ".join(described)


class GroupPool(Record):
    name: PoolName
    replicas: Annotated[int, Field(strict=True, ge=1, le=MAX_REPLICAS)]
    # Delegated from the supervisor: the grants of every member run.
    grants: Annotated[tuple[Grant, ...], Field(min_length=1, max_length=48)]
    run: RunTemplate
    triggers: Annotated[tuple[GroupTrigger, ...], Field(max_length=MAX_POOL_TRIGGERS)] = ()
    spend: GroupSpend | None = None
    expect_window: Annotated[tuple[WindowExpectation, ...], Field(max_length=16)] = ()
    drain_timeout_seconds: Annotated[int, Field(strict=True, ge=0, le=86400)] = 1800

    @model_validator(mode="after")
    def distinct_grants(self) -> Self:
        if len(set(self.grants)) != len(self.grants):
            raise ValueError("A pool repeats a grant")
        return self

    @model_validator(mode="after")
    def distinct_trigger_names(self) -> Self:
        names = [t.name for t in self.triggers if t.name is not None]
        if len(set(names)) != len(names):
            raise ValueError("A pool repeats a trigger name")
        return self


class GroupSpec(Record):
    supervisor: Identifier
    # Collection documents this group uses (ADR-034 decision 2.1).
    collections: Annotated[tuple[Identifier, ...], Field(max_length=32)] = ()
    spend: GroupSpend | None = None
    pools: Annotated[tuple[GroupPool, ...], Field(min_length=1, max_length=MAX_POOLS)]

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if len({p.name for p in self.pools}) != len(self.pools):
            raise ValueError("Pool names must be distinct")
        if len(set(self.collections)) != len(self.collections):
            raise ValueError("Collections must be distinct")
        if sum(p.replicas for p in self.pools) > MAX_MEMBERS:
            raise ValueError(f"A group has at most {MAX_MEMBERS} members")
        return self


class AgentGroup(Wire):
    """`PUT /v0.2/groups/{name}`: a declarative set of agent principals (ADR-034 P1)."""

    apiVersion: Literal["cardea/v1alpha1"]  # The Kubernetes field name.
    kind: Literal["AgentGroup"]
    metadata: GroupMetadata
    spec: GroupSpec
    # Server-owned; accepted and ignored so a `GET` body can be applied again.
    status: dict[str, JsonValue] | None = None
