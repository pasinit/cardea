"""Bounded versioned HTTP resource API on the private Unix socket and optional TLS listener."""

import json
import logging
from hashlib import sha256
from typing import Annotated, Any, Literal

import sqlalchemy as sa
from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cardea.kernel.lifecycle import ContractError
from cardea.kernel.models import KernelEvent, ResourceRef
from cardea.kernel.store import StoreError
from cardea.service import (
    approval_requests,
    board_owner,
    commands,
    groups,
    health,
    host_budget,
    host_operations,
    mailbox,
    needs_owner,
    objectives,
    pages,
    records,
    spend,
    team_status,
)
from cardea.service import events as intake
from cardea.service import (
    group_overview as overview,
)
from cardea.service.auth import Proof
from cardea.service.database import Fault, borrow
from cardea.service.kernel import Kernel
from cardea.service.models import (
    COLLECTION_NAME,
    RIGHTS,
    AgentGroup,
    AgentRunRequest,
    DelegationTaskRequest,
    ErrorBody,
    HostObjectTaskRequest,
    HostTaskRequest,
    OperationTaskRequest,
    Signal,
    TaskRequest,
    TaskView,
    TriggerSpec,
    now,
)
from cardea.service.pages import MAX_RESPONSE_BYTES
from cardea.service.policy import Policy
from cardea.service.profiles import for_runtime
from cardea.service.responses import (
    AgentReceipts,
    ApprovalDecided,
    ApprovalList,
    ApprovalView,
    BoardOwnerPostList,
    BoardOwnerPosts,
    BoardOwnerRead,
    BoardOwnerThread,
    BoardOwnerView,
    BoardOwnerWrote,
    ChildrenView,
    ClaimReleased,
    CollectionApplied,
    CollectionDeleted,
    CollectionView,
    ContentChunk,
    DeadMailActed,
    EventDelivered,
    GroupApplied,
    GroupDeleted,
    GroupOverview,
    GroupView,
    GroupWoken,
    HostBudgetView,
    Liveness,
    MailboxMessage,
    MailboxPage,
    MessageSent,
    NeedsOwner,
    ObjectiveView,
    OperationCatalog,
    OperationView,
    OwnerDecided,
    Readiness,
    ReconcileResult,
    RecordHistory,
    ReleaseRequest,
    RunCommands,
    RunOutput,
    RunView,
    StatusCalls,
    StatusChanges,
    StatusMail,
    StatusMailText,
    StatusMember,
    StatusRuns,
    StatusSpend,
    StatusStanding,
    StatusWork,
    SystemView,
    TaskReceipt,
    TriggerList,
    TriggerRemoved,
    TriggerScheduled,
    WakeRequest,
)

log = logging.getLogger(__name__)


def receipt_operation(conn: sa.Connection, runtime_id: str, task_id: str) -> str:
    fixed = for_runtime(runtime_id).receipt_operation
    if fixed is not None:
        return fixed
    latest = conn.exec_driver_sql(
        "SELECT operation_id FROM operations WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).first()
    if latest is None:
        raise Fault("receipt_unavailable", "Task has not admitted an operation", 409)
    return str(latest[0])


TaskID = Annotated[str, Path(pattern=r"^task-[0-9a-f]{32}$")]
TriggerPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,110}$")]
OperationID = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
GroupPath = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,39}$")]
MemberPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
Namespace = Annotated[str, Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
ITEM = f"^{COLLECTION_NAME}/[A-Za-z0-9][A-Za-z0-9._:-]{{0,127}}$"
CollectionPath = Annotated[str, Path(pattern=f"^{COLLECTION_NAME}$")]
ApprovalID = Annotated[str, Path(pattern=r"^req-[0-9a-f]{32}$")]
ObjectiveID = Annotated[str, Path(pattern=r"^obj-[0-9a-f]{32}$")]


DEFAULT_MAX_REQUEST_BYTES = 32768


ERROR_DESCRIPTIONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Content Too Large",
    415: "Unsupported Media Type",
    422: "Unprocessable Content",
    429: "Too Many Requests",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class Bounds:
    def __init__(self, app: ASGIApp, max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES) -> None:
        self.app = app
        self.max_request_bytes = max_request_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        body = bytearray()
        if headers.get(b"content-encoding", b"identity") != b"identity":
            await JSONResponse(
                {
                    "schema_version": "0.2",
                    "code": "unsupported_encoding",
                    "message": "Only identity content encoding is supported",
                },
                status_code=415,
            )(scope, receive, send)
            return
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_request_bytes:
                await JSONResponse(
                    {
                        "schema_version": "0.2",
                        "code": "request_too_large",
                        "message": f"Request exceeds {self.max_request_bytes} bytes",
                    },
                    status_code=413,
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        consumed = False

        async def bounded_receive() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        messages: list[Message] = []
        response_size = 0

        async def bounded_send(message: Message) -> None:
            nonlocal response_size
            response_size += len(message.get("body", b""))
            messages.append(message)

        await self.app(scope, bounded_receive, bounded_send)
        if response_size > MAX_RESPONSE_BYTES:
            await JSONResponse(
                {
                    "schema_version": "0.2",
                    "code": "response_too_large",
                    "message": "Use a smaller page",
                },
                status_code=413,
            )(scope, receive, send)
        else:
            for message in messages:
                await send(message)


def create_app(kernel: Kernel, max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES) -> FastAPI:
    """The v0.2 API; ``max_request_bytes`` is the host owner's request-body cap."""
    app = FastAPI(
        title="Cardea kernel",
        version="0.2",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        # Fixed descriptions: the defaults come from http.HTTPStatus, whose phrases vary by
        # Python version, and the committed API document must not.
        responses={
            status: {"model": ErrorBody, "description": description}
            for status, description in ERROR_DESCRIPTIONS.items()
        },
    )
    app.add_middleware(Bounds, max_request_bytes=max_request_bytes)

    bearer = HTTPBearer(auto_error=False)

    def authenticate(
        authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
        x_cardea_auth: Annotated[str, Header()] = "spiffe",
    ) -> Proof:
        if not authorization or authorization.scheme.lower() != "bearer":
            raise Fault("invalid_credential", "Bearer authentication is required", 401)
        return kernel.auth.validate(authorization.credentials, x_cardea_auth)

    Credential = Annotated[Proof, Depends(authenticate)]

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(
            {
                "schema_version": "0.2",
                "code": "http_error",
                "message": "HTTP request cannot be served",
            },
            status_code=error.status_code,
        )

    @app.exception_handler(Fault)
    async def fault_handler(request: Request, error: Fault) -> JSONResponse:
        return JSONResponse(
            {
                "schema_version": "0.2",
                "code": error.code,
                "message": error.message,
                **error.details,
            },
            status_code=error.status,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_handler(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {
                "schema_version": "0.2",
                "code": "invalid_request",
                "message": "Request does not match the versioned schema",
            },
            status_code=422,
        )

    @app.exception_handler(StoreError)
    @app.exception_handler(ContractError)
    async def conflict_handler(request: Request, error: StoreError | ContractError) -> JSONResponse:
        return JSONResponse(
            {
                "schema_version": "0.2",
                "code": str(error.code),
                "message": "Operation cannot be applied to current state",
            },
            status_code=409,
        )

    @app.exception_handler(Exception)
    async def unexpected_handler(request: Request, error: Exception) -> JSONResponse:
        log.error(
            "unhandled request error",
            exc_info=error,
            extra={"method": request.method, "path": request.url.path},
        )
        return JSONResponse(
            {
                "schema_version": "0.2",
                "code": "internal_error",
                "message": "Operation failed; inspect state before retry",
            },
            status_code=500,
        )

    @app.get("/v0.2/system", response_model=SystemView)
    def describe(proof: Credential) -> dict[str, Any]:
        with kernel.database.read() as conn:
            proof.resolve(conn)
            prefix = Policy(conn).recovery_prefix
        return {
            "schema_version": "0.2",
            "runtime": "canonical-json-v1",
            "host_execution": kernel.host is not None,
            "agent_execution": kernel.session is not None,
            "delegation_execution": kernel.host is not None,
            "new_namespace_prefix": prefix,
            "max_request_bytes": max_request_bytes,
            "max_task_request_bytes": kernel.max_task_request_bytes,
            "max_response_bytes": MAX_RESPONSE_BYTES,
        }

    @app.get("/v0.2/livez", response_model=Liveness)
    def livez() -> dict[str, Any]:
        """The kernel process answers. No credential and no state: it reads nothing, so it
        answers even while the store is locked or a dependency is down."""
        return {"schema_version": "0.2", "status": "ok"}

    @app.get(
        "/v0.2/readyz",
        response_model=Readiness,
        responses={503: {"model": Readiness, "description": "A readiness check failed"}},
    )
    def readyz(
        proof: Credential,
        response: Response,
        allow_paused: bool = False,
        mirror_max_age_seconds: Annotated[int, Query(ge=60, le=604800)] = (
            health.DEFAULT_MIRROR_AGE_SECONDS
        ),
        lease_grace_seconds: Annotated[int, Query(ge=0, le=86400)] = (
            health.DEFAULT_LEASE_GRACE_SECONDS
        ),
    ) -> dict[str, Any]:
        """Whether this kernel can do its work: HTTP 200 when every check passes, 503
        otherwise. Any enabled principal may ask, as for `/v0.2/system`; group names, task
        IDs and agent IDs appear only for namespaces where the caller holds
        `tasks.inspect`. `allow_paused=true` accepts a paused group (disabled supervisor)."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
        result = health.readiness(
            kernel,
            principal,
            allow_paused=allow_paused,
            mirror_max_age_seconds=mirror_max_age_seconds,
            lease_grace_seconds=lease_grace_seconds,
        )
        if not result["ready"]:
            response.status_code = 503
        return result

    @app.get("/v0.2/operations", response_model=OperationCatalog)
    def operations(proof: Credential, namespace: Namespace) -> dict[str, Any]:
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            policy = Policy(conn)
            allowed = []
            for operation in (
                *RIGHTS,
                *(("tasks.delegate",) if kernel.host else ()),
                *(host_operations.OPERATIONS if kernel.host else ()),
                # Agent runs (ADR-027) need model invocation plus their exposed operations.
                *(("models.invoke",) if kernel.session else ()),
            ):
                try:
                    policy.require(principal, namespace, operation)
                    policy.require("platform", namespace, operation)
                    if operation in host_operations.OPERATIONS:
                        policy.require(principal, namespace, operation, "delegate")
                        for required in ("objects.read", "objects.write", "tasks.submit"):
                            policy.require(principal, namespace, required)
                            policy.require("platform", namespace, required)
                            policy.require(principal, namespace, required, "delegate")
                        host_budget.available(conn, principal, namespace, reserve=True)
                except Fault:
                    continue
                allowed.append(operation)
            registered = []
            for name, descriptor in kernel.operations.descriptors.items():
                try:
                    for required in (
                        name,
                        "objects.read",
                        "objects.write",
                        "tasks.submit",
                        *descriptor.cardea.requires,
                    ):
                        policy.require(principal, namespace, required)
                        policy.require(principal, namespace, required, "delegate")
                        policy.require("platform", namespace, required)
                except Fault:
                    continue
                allowed.append(name)
                registered.append(
                    {
                        "name": name,
                        "tool": descriptor.tool,
                        "version": descriptor.cardea.version,
                        "effect": descriptor.cardea.effect,
                        "timeout_seconds": descriptor.cardea.timeout_seconds,
                        "max_output_bytes": descriptor.cardea.max_output_bytes,
                        "requires": list(descriptor.cardea.requires),
                        "retry": "read_only"
                        if descriptor.cardea.effect == "read"
                        else "reconciliation_required",
                    }
                )
        return {
            "schema_version": "0.2",
            "operations": allowed,
            "installed": [
                {
                    "name": name,
                    "description": host_operations.OPERATIONS[name],
                    "input_modes": ["inline_json", "object_version"],
                    "max_input_bytes": 16384,
                    "reserved_tool_milliseconds": 10000,
                    "reserved_output_bytes": 65536,
                    "network": "denied",
                    "output_scope": "task-owned",
                    "retry": "reconciliation_required",
                }
                for name in allowed
                if name in host_operations.OPERATIONS
            ],
            "registered": registered,
        }

    @app.get("/v0.2/host-budget", response_model=HostBudgetView)
    def budget(proof: Credential, namespace: Namespace) -> dict[str, Any]:
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            policy = Policy(conn)
            policy.require(principal, namespace, "tasks.inspect")
            policy.require("platform", namespace, "tasks.inspect")
            limits = (
                conn.exec_driver_sql(
                    "SELECT tool_ms,output_bytes,concurrency FROM host_budget_limits "
                    "WHERE principal_id=? AND namespace=?",
                    (principal, namespace),
                )
                .mappings()
                .first()
            )
            usage = (
                conn.exec_driver_sql(
                    "SELECT COALESCE(SUM(tool_ms),0) AS allocated_tool_ms,"
                    "COALESCE(SUM(output_bytes),0) AS allocated_output_bytes,"
                    "COALESCE(SUM(1-settled),0) AS active_reservations,"
                    "COALESCE(SUM(CASE WHEN settled=1 THEN tool_ms ELSE 0 END),0) "
                    "AS charged_tool_ms,"
                    "COALESCE(SUM(CASE WHEN settled=1 THEN output_bytes ELSE 0 END),0) "
                    "AS charged_output_bytes,"
                    "COALESCE(SUM(CASE WHEN settled=1 AND cleaned=0 THEN 1 ELSE 0 END),0) "
                    "AS cleanup_pending "
                    "FROM (SELECT tool_ms,output_bytes,settled,cleaned FROM host_reservations "
                    "WHERE principal_id=? AND namespace=? UNION ALL "
                    "SELECT tool_ms,output_bytes,settled,cleaned FROM agent_effects "
                    "WHERE principal_id=? AND namespace=? AND kind='tool')",
                    (principal, namespace, principal, namespace),
                )
                .mappings()
                .one()
            )
        return {"schema_version": "0.2", "limits": dict(limits) if limits else None, **dict(usage)}

    @app.put("/v0.2/triggers/{trigger_id}", response_model=TriggerScheduled)
    def schedule(trigger_id: TriggerPath, spec: TriggerSpec, proof: Credential) -> dict[str, Any]:
        if spec.trigger_id != trigger_id:
            raise Fault("trigger_mismatch", "Path and body trigger IDs differ", 422)
        return {"schema_version": "0.2", **kernel.schedule(proof, spec)}

    @app.post(
        "/v0.2/events/{trigger_id}",
        response_model=EventDelivered,
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    intake.STRUCTURED: {
                        "schema": {
                            "type": "object",
                            "description": "A CloudEvents 1.0 event in structured JSON mode, "
                            "signed with the Standard Webhooks headers webhook-id, "
                            "webhook-timestamp and webhook-signature.",
                            "required": ["specversion", "id", "source", "type"],
                            "properties": {
                                "specversion": {"const": "1.0"},
                                "id": {"type": "string"},
                                "source": {"type": "string"},
                                "type": {"type": "string"},
                                "subject": {"type": "string"},
                                "time": {"type": "string", "format": "date-time"},
                                "datacontenttype": {"type": "string"},
                                "data": {},
                            },
                        }
                    }
                },
            }
        },
    )
    async def deliver_event(trigger_id: TriggerPath, request: Request) -> JSONResponse:
        """An event trigger's inbound endpoint (ADR-035). It takes no bearer credential:
        the Standard Webhooks signature under the trigger's secret authenticates the
        sender, and the trigger's supervisor's live ceiling bounds the task."""
        body = await request.body()
        result = await run_in_threadpool(
            intake.deliver, kernel, trigger_id, dict(request.headers), body
        )
        # Every outcome is 202 so a Standard Webhooks sender stops retrying; `outcome` says
        # whether this delivery started a task, found the one it started, or matched nothing.
        return JSONResponse(result, status_code=202)

    @app.put("/v0.2/collections/{name}", response_model=CollectionApplied)
    def apply_collection(
        name: CollectionPath,
        document: records.CollectionDocument,
        proof: Credential,
        dry_run: Annotated[bool, Query()] = False,
    ) -> dict[str, Any]:
        """Apply a supervisor-managed Collection (ADR-034). The caller must be
        `spec.supervisor` and hold `groups.manage` in the namespace."""
        if document.metadata.name != name:
            raise Fault("collection_mismatch", "Path and body collection names differ", 422)
        with kernel.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            return records.apply_collection(conn, principal, document, dry_run=dry_run)

    @app.delete("/v0.2/collections/{name}", response_model=CollectionDeleted)
    def delete_collection(
        name: CollectionPath, namespace: Namespace, proof: Credential, dry_run: bool = False
    ) -> dict[str, Any]:
        """Delete a collection no group uses (ADR-034 decision 2.1). Held claims are
        released; records and history are kept. `dry_run=true` changes nothing."""
        with kernel.database.engine.connect() as conn:
            transaction = conn.begin()
            try:
                principal = proof.resolve(conn)
                result = records.delete_collection(conn, principal, namespace, name)
            except BaseException:
                transaction.rollback()
                raise
            if dry_run:
                transaction.rollback()
            else:
                transaction.commit()
        return {"schema_version": "0.2", "dry_run": dry_run, **result}

    @app.post("/v0.2/collections/{name}/records/{record_id}/release", response_model=ClaimReleased)
    def release_claim(
        name: CollectionPath,
        record_id: Annotated[str, Path(pattern=r"^rec-[0-9a-f]{32}$")],
        body: ReleaseRequest,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """The collection's supervisor releases a stuck claim (the HTTP form of
        `records.force_release`). Authority is checked live; the change is recorded in the
        record's history and the journal. Releasing a free record changes nothing."""
        with kernel.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            result = records.release_claim(conn, principal, namespace, name, record_id, body.reason)
        return {"schema_version": "0.2", **result}

    @app.get("/v0.2/collections/{name}", response_model=CollectionView)
    def get_collection(name: CollectionPath, proof: Credential, namespace: Namespace) -> Any:
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            return records.get_collection(conn, principal, namespace, name)

    @app.get("/v0.2/collections/{name}/records/{record_id}/events", response_model=RecordHistory)
    def record_history(
        name: CollectionPath,
        record_id: Annotated[str, Path(pattern=r"^rec-[0-9a-f]{32}$")],
        proof: Credential,
        namespace: Namespace,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> Any:
        """A record's append-only history; the supervisor or a `record:<name>/read` holder."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            return records.history(conn, principal, namespace, name, record_id, after, limit)

    @app.post("/v0.2/objectives", response_model=ObjectiveView, status_code=201)
    def create_objective(request: objectives.ObjectiveRequest, proof: Credential) -> dict[str, Any]:
        """The owner sets an objective (ADR-045): acceptance criteria with at least one
        observed, a lead, and the verifier pool that decides the judged ones. The caller and
        the platform must hold `objectives.manage` in the namespace; the client key makes a
        repeat return the objective already created."""
        with kernel.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            created = objectives.create_root(conn, principal, request, kernel.operations, now())
        return {"schema_version": "0.2", **created}

    @app.get("/v0.2/objectives/{objective_id}", response_model=ObjectiveView)
    def get_objective(objective_id: ObjectiveID, proof: Credential) -> dict[str, Any]:
        """An objective with its criteria, rounds and verdicts. Only its owner, its lead and
        its verifier pool see it; anyone else gets 404."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn, allow_disabled=True)
            found = objectives.read(conn, principal, objective_id)
        return {"schema_version": "0.2", **found}

    @app.post("/v0.2/objectives/{objective_id}/cancel", response_model=ObjectiveView)
    def cancel_objective(objective_id: ObjectiveID, proof: Credential) -> dict[str, Any]:
        """The owner withdraws an objective; a round still being verified closes as failed.
        Repeating it changes nothing."""
        with kernel.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            cancelled = objectives.cancel(conn, principal, objective_id, now(), kernel.runtime_id)
        return {"schema_version": "0.2", **cancelled}

    @app.delete("/v0.2/triggers/{trigger_id}", response_model=TriggerRemoved)
    def unschedule(trigger_id: TriggerPath, proof: Credential) -> dict[str, Any]:
        return {"schema_version": "0.2", **kernel.unschedule(proof, trigger_id)}

    @app.post("/v0.2/mailbox", response_model=MessageSent, status_code=201)
    def send_mail(message: mailbox.SendMessage, proof: Credential) -> dict[str, Any]:
        """A supervisor sends one message (ADR-034 decision 4.2). The caller and the
        platform must allow `mail:<address>` in the namespace; the client key makes a
        repeat return the message already sent."""
        with kernel.database.engine.begin() as conn, borrow(conn) as tx:
            principal = proof.resolve(conn)
            policy = Policy(conn)
            policy.principal(principal)
            mailbox.authorize_supervisor(policy, principal, message.namespace, message.to)
            sent = mailbox.send(
                conn,
                tx,
                namespace=message.namespace,
                sender_id=principal,
                supervisor_id=principal,
                to=message.to,
                parts=message.parts,
                runtime_id=kernel.runtime_id,
                at=now(),
                record=message.record,
                max_deliveries=message.max_deliveries,
                client_key=message.client_key,
                owner_kind=message.kind,
            )
        return {"schema_version": "0.2", **sent}

    @app.get("/v0.2/mailbox", response_model=MailboxPage)
    def list_mail(
        namespace: Namespace,
        proof: Credential,
        after: Annotated[str, Query(max_length=64)] = "",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        """Messages of a namespace the caller sent, supervises or receives, oldest first,
        each with every delivery and its history; one size-bounded page."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            Policy(conn).principal(principal)
            start = ("", "")
            if after:
                row = conn.exec_driver_sql(
                    "SELECT created_at,message_id FROM mailbox_messages "
                    "WHERE message_id=? AND namespace=?",
                    (after, namespace),
                ).first()
                if row is None:
                    raise Fault("invalid_cursor", "Cursor does not name a message", 400)
                start = (str(row[0]), str(row[1]))
            rows = (
                conn.exec_driver_sql(
                    "SELECT m.* FROM mailbox_messages m WHERE m.namespace=? "
                    "AND (m.created_at,m.message_id) > (?,?) AND (m.sender_id=? "
                    "OR m.supervisor_id=? OR EXISTS (SELECT 1 FROM mailbox_deliveries d "
                    "WHERE d.message_id=m.message_id AND d.recipient_id=?)) "
                    "ORDER BY m.created_at,m.message_id LIMIT ?",
                    (namespace, *start, principal, principal, principal, limit + 1),
                )
                .mappings()
                .all()
            )
            envelope = {"schema_version": "0.2", "next": ""}
            listed, cursor = pages.page(
                rows[:limit],
                lambda r: str(r["message_id"]),
                lambda r: mailbox.view(conn, r),
                envelope,
                limit,
            )
        if cursor is None and len(rows) > limit:
            cursor = str(rows[limit - 1]["message_id"])
        return {"schema_version": "0.2", "messages": listed, "next": cursor}

    @app.get("/v0.2/mailbox/{message_id}", response_model=MailboxMessage)
    def read_mail(
        message_id: Annotated[str, Path(pattern=r"^[0-9a-f-]{36}$")], proof: Credential
    ) -> dict[str, Any]:
        """One message the caller sent, supervises or receives, with delivery history."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            Policy(conn).principal(principal)
            found = mailbox.message(conn, principal, message_id)
        return {"schema_version": "0.2", "message": found}

    @app.put("/v0.2/groups/{name}", response_model=GroupApplied)
    def apply_group(
        name: GroupPath, group: AgentGroup, proof: Credential, dry_run: bool = False
    ) -> dict[str, Any]:
        """Apply an AgentGroup manifest (ADR-034). The caller must be `spec.supervisor` and
        hold `groups.manage`; `dry_run=true` returns the plan and changes nothing."""
        return groups.apply(kernel, proof, name, group, dry_run)

    @app.get("/v0.2/groups/{name}", response_model=GroupView)
    def read_group(name: GroupPath, namespace: Namespace, proof: Credential) -> dict[str, Any]:
        return groups.read(kernel, proof, namespace, name)

    @app.post("/v0.2/groups/{name}/wake", response_model=GroupWoken)
    def wake_member(
        name: GroupPath, body: WakeRequest, namespace: Namespace, proof: Credential
    ) -> dict[str, Any]:
        """The group's supervisor starts one run of a member now, from the member's first
        trigger. The same `client_key` never starts a second run (it returns the first,
        `replayed`); a member already running is refused (`member_busy`)."""
        return {
            "schema_version": "0.2",
            **groups.wake(kernel, proof, namespace, name, body.member, body.client_key),
        }

    @app.get("/v0.2/groups/{name}/overview", response_model=GroupOverview)
    def group_overview(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        events: Annotated[int, Query(ge=0, le=100)] = 20,
    ) -> dict[str, Any]:
        """A supervisor's overview of a group (ADR-034 amendment 2026-11-16), read in one
        snapshot: members and their runs and claims, each listed collection's counts and
        claimed records, mailbox counts, open approvals, spend and the latest journal
        events. The rights are those of `GET /v0.2/groups/{name}`."""
        return overview.overview(kernel, proof, namespace, name, events)

    @app.get("/v0.2/groups/{name}/status/work", response_model=StatusWork)
    def status_work(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        collection: Annotated[str | None, Query(pattern=f"^{COLLECTION_NAME}$")] = None,
        state: Annotated[str | None, Query(max_length=64)] = None,
        holder: Annotated[str | None, Query(max_length=128)] = None,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """Read-only: the group's records by state and live holder, one page."""
        return team_status.work(
            kernel,
            proof,
            namespace,
            name,
            collection=collection,
            state=state,
            holder=holder,
            after=after,
            limit=limit,
        )

    @app.get("/v0.2/groups/{name}/status/runs", response_model=StatusRuns)
    def status_runs(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        active: bool = False,
        member: Annotated[str | None, Query(pattern=mailbox.IDENTIFIER, max_length=128)] = None,
        after: Annotated[str, Query(max_length=64)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """Read-only: the members' runs, newest first, with outcome and cost; `member`
        keeps one principal's runs."""
        return team_status.runs(
            kernel, proof, namespace, name, active=active, after=after, limit=limit, member=member
        )

    @app.get("/v0.2/groups/{name}/status/members/{member}", response_model=StatusMember)
    def status_member(
        name: GroupPath, member: MemberPath, namespace: Namespace, proof: Credential
    ) -> dict[str, Any]:
        """Read-only, supervisor only: one member's standing grants and saved memory."""
        return team_status.member(kernel, proof, namespace, name, member)

    @app.get("/v0.2/groups/{name}/status/calls", response_model=StatusCalls)
    def status_calls(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        task_id: Annotated[str, Query(pattern=mailbox.IDENTIFIER, max_length=128)],
        after: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """Read-only, supervisor only: one run's tool calls (receipts), newest first."""
        return team_status.calls(
            kernel, proof, namespace, name, task_id=task_id, after=after, limit=limit
        )

    @app.get("/v0.2/groups/{name}/status/mail", response_model=StatusMail)
    def status_mail(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        after: Annotated[str, Query(max_length=64)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """Read-only: messages between the group's roles, newest first, without bodies."""
        return team_status.mail(kernel, proof, namespace, name, after=after, limit=limit)

    @app.get("/v0.2/groups/{name}/status/mail/text", response_model=StatusMailText)
    def status_mail_text(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        member: Annotated[str | None, Query(pattern=mailbox.IDENTIFIER, max_length=128)] = None,
        item: Annotated[str | None, Query(pattern=ITEM)] = None,
        after: Annotated[str, Query(max_length=64)] = "",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict[str, Any]:
        """Read-only, supervisor only: the group's messages with full text, newest first,
        filtered by `member` (sender or recipient) and by `item` (`<collection>/<record_id>`)."""
        return team_status.mail_text(
            kernel, proof, namespace, name, member=member, item=item, after=after, limit=limit
        )

    @app.get("/v0.2/groups/{name}/status/changes", response_model=StatusChanges)
    def status_changes(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        state: Annotated[Literal["all", "open", "merged"], Query()] = "all",
        after: Annotated[str, Query(max_length=256)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """Read-only: pull requests the group opened and their review state, from the
        kernel's receipts."""
        return team_status.changes(
            kernel, proof, namespace, name, state=state, after=after, limit=limit
        )

    @app.get("/v0.2/groups/{name}/status/spend", response_model=StatusSpend)
    def status_spend(name: GroupPath, namespace: Namespace, proof: Credential) -> dict[str, Any]:
        """Read-only: spend against the group's, each pool's and the host's ceilings."""
        return team_status.ceilings(kernel, proof, namespace, name)

    @app.get("/v0.2/groups/{name}/status/standing", response_model=StatusStanding)
    def status_standing(name: GroupPath, namespace: Namespace, proof: Credential) -> dict[str, Any]:
        """Read-only: what is paused (group, members) and what host rules are waived."""
        return team_status.standing(kernel, proof, namespace, name)

    @app.get("/v0.2/groups/{name}/needs-owner", response_model=NeedsOwner)
    def needs_owner_view(
        name: GroupPath, namespace: Namespace, proof: Credential
    ) -> dict[str, Any]:
        """Read-only: the group's work items waiting on the owner, and what each needs."""
        return needs_owner.view(kernel, proof, namespace, name)

    @app.post("/v0.2/groups/{name}/needs-owner/{record_id}/decision", response_model=OwnerDecided)
    def needs_owner_decide(
        name: GroupPath,
        record_id: Annotated[str, Path(pattern=r"^rec-[0-9a-f]{32}$")],
        body: needs_owner.OwnerDecision,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """The owner's decision on an item waiting on them, recorded in `decisions`."""
        return needs_owner.decide(kernel, proof, namespace, name, record_id, body)

    @app.post(
        "/v0.2/groups/{name}/needs-owner/dead-mail/{delivery_id}", response_model=DeadMailActed
    )
    def needs_owner_dead_mail(
        name: GroupPath,
        delivery_id: Annotated[int, Path(ge=1)],
        body: needs_owner.DeadMailAction,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """The owner retries or discards undeliverable mail; each leaves a receipt."""
        return needs_owner.act_on_dead_mail(kernel, proof, namespace, name, delivery_id, body)

    @app.get("/v0.2/groups/{name}/board", response_model=BoardOwnerView)
    def board_owner_view(
        name: GroupPath, namespace: Namespace, proof: Credential
    ) -> dict[str, Any]:
        """Read-only, supervisor: the board's channels and what is new to the owner."""
        return board_owner.overview(kernel, proof, namespace, name)

    @app.get("/v0.2/groups/{name}/board/posts", response_model=BoardOwnerPosts)
    def board_owner_posts(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        channel: Annotated[str, Query(pattern=r"^[a-z][a-z0-9-]{0,31}$")],
        before: Annotated[int | None, Query(ge=1)] = None,
    ) -> dict[str, Any]:
        """Read-only, supervisor: a channel's top-level posts, newest first."""
        return board_owner.posts(kernel, proof, namespace, name, channel, before)

    @app.get("/v0.2/groups/{name}/board/search", response_model=BoardOwnerPostList)
    def board_owner_search(
        name: GroupPath,
        namespace: Namespace,
        proof: Credential,
        query: Annotated[str, Query(min_length=1, max_length=200)],
    ) -> dict[str, Any]:
        """Read-only, supervisor: posts matching the words of `query`, archived ones too."""
        return board_owner.search(kernel, proof, namespace, name, query)

    @app.get("/v0.2/groups/{name}/board/posts/{post_id}", response_model=BoardOwnerThread)
    def board_owner_thread(
        name: GroupPath,
        post_id: Annotated[int, Path(ge=1)],
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """Read-only, supervisor: one post and its replies."""
        return board_owner.thread(kernel, proof, namespace, name, post_id)

    @app.post("/v0.2/groups/{name}/board/posts", response_model=BoardOwnerWrote, status_code=201)
    def board_owner_post(
        name: GroupPath,
        body: board_owner.OwnerPost,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """Supervisor: a post by the owner, through the board's limits and content gate."""
        return board_owner.create(kernel, proof, namespace, name, body)

    @app.post(
        "/v0.2/groups/{name}/board/posts/{post_id}/replies",
        response_model=BoardOwnerWrote,
        status_code=201,
    )
    def board_owner_reply(
        name: GroupPath,
        post_id: Annotated[int, Path(ge=1)],
        body: board_owner.OwnerReply,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """Supervisor: a reply by the owner."""
        return board_owner.reply(kernel, proof, namespace, name, post_id, body)

    @app.post("/v0.2/groups/{name}/board/posts/{post_id}/pin", response_model=BoardOwnerWrote)
    def board_owner_pin(
        name: GroupPath,
        post_id: Annotated[int, Path(ge=1)],
        body: board_owner.OwnerPin,
        namespace: Namespace,
        proof: Credential,
    ) -> dict[str, Any]:
        """Supervisor: pin or unpin a post."""
        return board_owner.pin(kernel, proof, namespace, name, post_id, body)

    @app.post("/v0.2/groups/{name}/board/read", response_model=BoardOwnerRead)
    def board_owner_read(
        name: GroupPath, namespace: Namespace, proof: Credential
    ) -> dict[str, Any]:
        """Supervisor: mark everything on the board as read by the owner."""
        return board_owner.mark_read(kernel, proof, namespace, name)

    @app.delete("/v0.2/groups/{name}", response_model=GroupDeleted)
    def delete_group(
        name: GroupPath, namespace: Namespace, proof: Credential, dry_run: bool = False
    ) -> dict[str, Any]:
        """Deleting drains every member (ADR-034 decision 1.5): the group is `deleting`
        until the last member is removed, then `deleted`."""
        return groups.delete(kernel, proof, namespace, name, dry_run)

    @app.get("/v0.2/tasks/{task_id}/run", response_model=RunView)
    def run_view(
        task_id: TaskID,
        proof: Credential,
        after: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    ) -> dict[str, Any]:
        """What a run did: state, output, its calls (one size-bounded page) and evidence."""
        with kernel.database.read() as conn, borrow(conn) as tx:
            principal = proof.resolve(conn)
            Policy(conn).access(principal, task_id, "tasks.inspect")
            task = tx.get_task(task_id)
            namespace = Policy(conn).binding(task_id)["namespace"]
            documents: dict[str, Any] = {}
            truncated: dict[str, bool] = {}
            for suffix in ("output", "verification"):
                try:
                    stored = tx.latest_object(
                        ResourceRef(namespace=namespace, resource_id=f"{task_id}.{suffix}")
                    )
                    document: object = json.loads(tx.read_object(stored))
                except StoreError:
                    document = None
                documents[suffix], truncated[suffix] = pages.bounded_document(document)
            consumed = mailbox.consumed_by(conn, task_id)
            costs = spend.view(conn, task_id)
            recorded = commands.summary(conn, task_id)
            # In the order they were made: an agent run's context calls come first.
            receipts = sorted(
                tx.list_operations(task_id), key=lambda r: (r.created_at, r.request.operation_id)
            )
        envelope = {
            "schema_version": "0.2",
            "task_id": task_id,
            "state": task.state.value,
            "failure": task.failure,
            "created_at": task.created_at.isoformat(),
            "updated_at": task.updated_at.isoformat(),
            "attempt": task.checkpoint.state.get("attempt") if task.checkpoint else None,
            "messages_consumed": consumed,
            "spend": costs,
            "output": documents["output"],
            "output_truncated": truncated["output"],
            "verification": documents["verification"],
            "verification_truncated": truncated["verification"],
            "calls_total": len(receipts),
            "calls_next": "",
            **recorded,
        }
        calls, cursor = pages.page(
            pages.after(receipts, lambda r: r.request.operation_id, after),
            lambda r: r.request.operation_id,
            lambda r: pages.call_summary(r, kernel.run_preview_bytes),
            envelope,
            limit,
        )
        return {**envelope, "calls": calls, "calls_next": cursor}

    @app.get("/v0.2/tasks/{task_id}/run/commands", response_model=RunCommands)
    def run_commands(
        task_id: TaskID,
        proof: Credential,
        after: Annotated[str, Query(max_length=20)] = "",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> dict[str, Any]:
        """The tool calls of a workspace session, in order, with the host owner's flags
        (ADR-042): one size-bounded page; pass `commands_next` as `after` for the next."""
        # A sequence number: ASCII digits only (`str.isdigit` also accepts `²`), within SQLite's
        # integer range.
        if after and not (after.isascii() and after.isdigit() and int(after) < 2**63):
            raise Fault("invalid_cursor", "Cursor does not name a record of this run", 400)
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            Policy(conn).access(principal, task_id, "tasks.inspect")
            counts = commands.summary(conn, task_id)
            # One more than the page, so a following page is noticed.
            rows = commands.listing(conn, task_id, int(after or 0), limit + 1)
        envelope = {
            "schema_version": "0.2",
            "task_id": task_id,
            **counts,
            "commands_next": "",
        }
        page, cursor = pages.page(rows, lambda r: str(r["seq"]), lambda r: r, envelope, limit)
        return {**envelope, "commands": page, "commands_next": cursor}

    @app.get("/v0.2/triggers", response_model=TriggerList)
    def triggers(
        proof: Credential,
        after: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=20)] = 20,
        history: Annotated[int, Query(ge=0, le=50)] = 20,
    ) -> dict[str, Any]:
        """Read-only: the caller's own triggers (as supervisor) and recent slot history."""
        with kernel.database.read() as conn:
            principal = proof.resolve(conn)
            policy = Policy(conn)
            rows = (
                conn.exec_driver_sql(
                    "SELECT * FROM triggers WHERE supervisor_id=? AND trigger_id>? "
                    "ORDER BY trigger_id LIMIT ?",
                    (principal, after, limit),
                )
                .mappings()
                .all()
            )
            listed = []
            for row in rows:
                try:
                    policy.require(principal, row["namespace"], "tasks.inspect")
                    policy.require("platform", row["namespace"], "tasks.inspect")
                except Fault:
                    continue
                events = (
                    conn.exec_driver_sql(
                        "SELECT event_id,kind,slot,task_id,code,detail_json,at "
                        "FROM trigger_events WHERE trigger_id=? ORDER BY event_id DESC LIMIT ?",
                        (row["trigger_id"], history),
                    )
                    .mappings()
                    .all()
                )
                deliveries = (
                    conn.exec_driver_sql(
                        "SELECT delivery_id,source,event_id,event_type,outcome,task_id,code,at "
                        "FROM trigger_deliveries WHERE trigger_id=? "
                        "ORDER BY delivery_id DESC LIMIT ?",
                        (row["trigger_id"], history),
                    )
                    .mappings()
                    .all()
                )
                listed.append(
                    {
                        "trigger_id": row["trigger_id"],
                        "kind": row["kind"],
                        "deliveries": [dict(d) for d in deliveries],
                        "namespace": row["namespace"],
                        "definition": json.loads(row["definition_json"]),
                        "definition_sha256": row["definition_sha256"],
                        "enabled": bool(row["enabled"]),
                        "removed": bool(row["removed"]),
                        "last_slot": row["last_slot"],
                        "events": [
                            {
                                **{k: e[k] for k in ("event_id", "kind", "slot", "task_id")},
                                "code": e["code"],
                                "at": e["at"],
                                "detail": json.loads(e["detail_json"]),
                            }
                            for e in events
                        ],
                    }
                )
        return {
            "schema_version": "0.2",
            "triggers": listed,
            "next": rows[-1]["trigger_id"] if len(rows) == limit else None,
        }

    @app.post("/v0.2/tasks", response_model=TaskView, status_code=202)
    def submit(request: TaskRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.post("/v0.2/host-tasks", response_model=TaskView, status_code=202)
    def submit_host(request: HostTaskRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.post("/v0.2/host-object-tasks", response_model=TaskView, status_code=202)
    def submit_host_object(request: HostObjectTaskRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.post("/v0.2/agent-runs", response_model=TaskView, status_code=202)
    def submit_agent_run(request: AgentRunRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.post("/v0.2/operation-tasks", response_model=TaskView, status_code=202)
    def submit_operation(request: OperationTaskRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.post("/v0.2/delegation-tasks", response_model=TaskView, status_code=202)
    def submit_delegation(request: DelegationTaskRequest, proof: Credential) -> TaskView:
        return kernel.submit(proof, request)

    @app.get("/v0.2/tasks/{task_id}/children", response_model=ChildrenView)
    def children(task_id: TaskID, proof: Credential) -> dict[str, Any]:
        from cardea.service.delegation import parent_usage

        with kernel.database.read() as conn:
            Policy(conn).access(proof.resolve(conn), task_id, "tasks.inspect")
            return {
                "schema_version": "0.2",
                "children": [
                    dict(r)
                    for r in conn.exec_driver_sql(
                        "SELECT slot,child_id,message_id FROM delegation_links "
                        "WHERE parent_id=? ORDER BY slot",
                        (task_id,),
                    ).mappings()
                ],
                "usage": parent_usage(conn, task_id),
            }

    @app.post(
        "/v0.2/tasks/{task_id}/operations/{operation_id}/reconcile", response_model=ReconcileResult
    )
    def reconcile(task_id: TaskID, operation_id: OperationID, proof: Credential) -> dict[str, Any]:
        from cardea.service.operation_runtime import OperationRuntime

        with kernel.database.read() as conn, borrow(conn) as tx:
            principal = proof.resolve(conn)
            name = tx.get_operation(task_id, operation_id).request.name
            Policy(conn).access(principal, task_id, name)
        state = OperationRuntime(kernel).reconcile(task_id, operation_id)
        return {"schema_version": "0.2", "state": state}

    @app.get("/v0.2/tasks/{task_id}/agent-receipts", response_model=AgentReceipts)
    def agent_receipts(
        task_id: TaskID,
        proof: Credential,
        after: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=500)] = 500,
    ) -> dict[str, Any]:
        """Receipts of an agent's calls, one size-bounded page at a time.

        An agent run (ADR-027) receipts each context and tool call as an operation ``ctx-NN`` /
        ``call-NNNN``. Tasks of the removed M3 incident profile (ADR-016, ADR-032) keep their
        historical receipts, listed from that profile's table.
        """
        with kernel.database.read() as conn, borrow(conn) as tx:
            Policy(conn).access(proof.resolve(conn), task_id, "tasks.inspect")
            if tx.get_task(task_id).runtime_id == "agent-run-v1":
                receipts = [
                    r
                    for r in tx.list_operations(task_id)
                    if r.request.operation_id.startswith(("ctx-", "call-"))
                ]
            else:
                rows = conn.exec_driver_sql(
                    "SELECT operation_id FROM agent_effects WHERE task_id=? ORDER BY operation_id",
                    (task_id,),
                ).all()
                receipts = [tx.get_operation(task_id, r[0]) for r in rows]
        envelope = {"schema_version": "0.2", "next": ""}
        listed, cursor = pages.page(
            pages.after(receipts, lambda r: r.request.operation_id, after),
            lambda r: r.request.operation_id,
            lambda r: r,
            envelope,
            limit,
        )
        return {"schema_version": "0.2", "receipts": listed, "next": cursor}

    @app.get("/v0.2/tasks/{task_id}/operations/{operation_id}", response_model=OperationView)
    def operation(task_id: TaskID, operation_id: OperationID, proof: Credential) -> dict[str, Any]:
        """One operation's full receipt, with its whole arguments and result."""
        with kernel.database.read() as conn, borrow(conn) as tx:
            Policy(conn).access(proof.resolve(conn), task_id, "tasks.inspect")
            return {"schema_version": "0.2", "receipt": tx.get_operation(task_id, operation_id)}

    @app.get("/v0.2/approvals", response_model=ApprovalList)
    def approvals(
        proof: Credential,
        namespace: Namespace,
        state: Annotated[
            str,
            Query(pattern=r"^(pending|approved|executed|rejected|expired|withdrawn|void)$"),
        ] = "pending",
        after: Annotated[str, Query(max_length=128)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> dict[str, Any]:
        """Approval requests (ADR-036) the caller may decide or supervises, without arguments."""
        return approval_requests.listing(kernel, proof, namespace, state, after, limit)

    @app.get("/v0.2/approvals/{request_id}", response_model=ApprovalView)
    def approval(request_id: ApprovalID, proof: Credential) -> dict[str, Any]:
        """The whole frozen intent; needs `approve` for the operation or to supervise the task."""
        return approval_requests.inspect(kernel, proof, request_id)

    @app.post("/v0.2/approvals/{request_id}/decision", response_model=ApprovalDecided)
    def decide(
        request_id: ApprovalID, body: approval_requests.DecisionRequest, proof: Credential
    ) -> dict[str, Any]:
        """Approve or reject; idempotent by `decision_id`, and the first commit wins."""
        return approval_requests.decide(kernel, proof, request_id, body)

    @app.get("/v0.2/tasks/{task_id}", response_model=TaskView)
    def inspect(task_id: TaskID, proof: Credential) -> TaskView:
        return kernel.inspect(proof, task_id)

    @app.post("/v0.2/tasks/{task_id}/cancel", response_model=TaskView)
    def cancel(task_id: TaskID, signal: Signal, proof: Credential) -> TaskView:
        return kernel.control(proof, task_id, signal, "cancel")

    @app.post("/v0.2/tasks/{task_id}/resume", response_model=TaskView)
    def resume(task_id: TaskID, signal: Signal, proof: Credential) -> TaskView:
        return kernel.control(proof, task_id, signal, "resume")

    @app.get("/v0.2/tasks/{task_id}/events", response_model=list[KernelEvent])
    def events(
        task_id: TaskID,
        proof: Credential,
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
    ) -> list[KernelEvent]:
        with kernel.database.read() as conn, borrow(conn) as tx:
            Policy(conn).access(proof.resolve(conn), task_id, "events.read")
            return list(tx.read_events(task_id=task_id, after_cursor=after, limit=limit))

    @app.get("/v0.2/tasks/{task_id}/output", response_model=RunOutput)
    def output(task_id: TaskID, proof: Credential) -> dict[str, Any]:
        with kernel.database.read() as conn, borrow(conn) as tx:
            binding = Policy(conn).access(proof.resolve(conn), task_id, "objects.read")
            version = tx.latest_object(
                ResourceRef(namespace=binding["namespace"], resource_id=f"{task_id}.output")
            )
            stored = tx.read_object(version)
        content = json.loads(stored)
        body = {
            "schema_version": "0.2",
            "artifact": version,
            "content": content,
            "content_omitted": False,
            "content_bytes": len(stored),
            "content_sha256": sha256(stored).hexdigest(),
        }
        if pages.encoded_size(body) > pages.PAGE_BUDGET:
            body |= {"content": None, "content_omitted": True}
        return body

    @app.get("/v0.2/tasks/{task_id}/output/content", response_model=ContentChunk)
    def output_content(
        task_id: TaskID, proof: Credential, offset: Annotated[int, Query(ge=0)] = 0
    ) -> dict[str, Any]:
        """The stored output document's bytes, in base64 chunks."""
        with kernel.database.read() as conn, borrow(conn) as tx:
            binding = Policy(conn).access(proof.resolve(conn), task_id, "objects.read")
            version = tx.latest_object(
                ResourceRef(namespace=binding["namespace"], resource_id=f"{task_id}.output")
            )
            stored = tx.read_object(version)
        return pages.chunk(stored, offset)

    @app.get("/v0.2/tasks/{task_id}/receipt", response_model=TaskReceipt)
    def receipt(task_id: TaskID, proof: Credential) -> dict[str, Any]:
        with kernel.database.read() as conn, borrow(conn) as tx:
            Policy(conn).access(proof.resolve(conn), task_id, "tasks.inspect")
            return {
                "schema_version": "0.2",
                "digest_format": "legacy-v0.1",
                "receipt": tx.get_operation(
                    task_id, receipt_operation(conn, tx.get_task(task_id).runtime_id, task_id)
                ),
            }

    from cardea.runtime.a2a import routes

    app.router.routes.extend(routes(kernel))
    return app
