"""Authenticated application handlers; all acknowledged changes share SQLite commits."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Any, cast
from uuid import uuid4

import sqlalchemy as sa
from dbos import DBOSClient, EnqueueOptions
from pydantic import JsonValue

from cardea.hosts.debian import Host
from cardea.kernel.models import BudgetLimits, Task, TaskState
from cardea.kernel.store import KernelTransaction
from cardea.runtime.agent_session import AgentSession
from cardea.service import (
    approval_requests,
    artifacts,
    commands,
    content_gate,
    context_sources,
    host_budget,
    loopback,
    mailbox,
    mirror,
    replies,
    spend,
)
from cardea.service import calls as call_records
from cardea.service.approval_requests import waiting_for, withdraw
from cardea.service.artifact_claims import ArtifactClaims
from cardea.service.auth import IdentityProvider, Proof
from cardea.service.board import Board
from cardea.service.confined import (
    ConfinedAgentSession,
    StoreArtifacts,
    WorkerFailed,
    Workers,
    confined_handler,
    confined_reconciler,
    job_id,
)
from cardea.service.credentials import Credentials
from cardea.service.database import Database, Fault, borrow
from cardea.service.harnesses import Catalog, Harnesses, check_harness_grants
from cardea.service.mailbox import BUILTIN
from cardea.service.mailbox import is_group_address as mailbox_address
from cardea.service.models import (
    APPROVAL_OPERATIONS,
    BOARD_OPERATIONS,
    CLAIMS_OPERATIONS,
    DEFAULT_MAX_TASK_REQUEST_BYTES,
    DISABLED_REQUEST_PREFIX,
    OBJECTIVE_GRANT_PREFIX,
    OBJECTIVE_OPERATIONS,
    RECORD_GRANT_PREFIX,
    RECORD_OPERATIONS,
    AgentRunRequest,
    AgentTools,
    AttemptLogging,
    BaseHostTaskRequest,
    ContentGateConfig,
    DelegationTaskRequest,
    Egress,
    EventTriggers,
    HostObjectTaskRequest,
    ObjectPermission,
    OperationTaskRequest,
    Permission,
    Provisioning,
    ReceiptExport,
    Signal,
    TaskRequest,
    TaskView,
    TriggerSpec,
    now,
)
from cardea.service.objectives import Objectives
from cardea.service.operations import (
    KERNEL_RIGHTS,
    FollowOn,
    Handler,
    OperationContext,
    OperationRejected,
    Reconciler,
    Reconciliation,
    Registry,
    check_context,
)
from cardea.service.policy import Policy, object_key
from cardea.service.profiles import (
    AGENT_RUN_QUEUE,
    AGENT_RUN_WORKFLOW,
    DELEGATION_QUEUE,
    DELEGATION_WORKFLOW,
    HOST_WORKFLOW,
    OPERATION_WORKFLOW,
    QUEUE,
    WORKFLOW,
    Profile,
    for_request,
    for_runtime,
    runtime_ids,
)
from cardea.service.records import Records
from cardea.service.triggers import check_size
from cardea.service.triggers import install as install_triggers

__all__ = [
    "AGENT_RUN_QUEUE",
    "AGENT_RUN_WORKFLOW",
    "DELEGATION_QUEUE",
    "DELEGATION_WORKFLOW",
    "HOST_WORKFLOW",
    "OPERATION_WORKFLOW",
    "QUEUE",
    "WORKFLOW",
]
TERMINAL = {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}
# Limits a profile does not mention are zero (concurrency one), as before profiles existed.
UNLIMITED = {
    "max_model_calls": 0,
    "max_model_tokens": 0,
    "max_tool_milliseconds": 0,
    "max_output_bytes": 0,
    "max_concurrent_operations": 1,
}


def workflow_id(task_id: str) -> str:
    return f"cardea:{task_id}"


def view(conn: sa.Connection, task_id: str) -> TaskView:
    binding = Policy(conn).binding(task_id)
    with borrow(conn) as tx:
        task = tx.get_task(task_id)
    return TaskView(
        task=task,
        supervisor_id=binding["supervisor_id"],
        agent_id=binding["agent_id"],
        runtime_principal_id=binding["runtime_id"],
        namespace=binding["namespace"],
        grants=json.loads(binding["grants_json"]),
        request_digest=binding["request_digest"],
        waiting_for=waiting_for(conn, task_id) if task.state is TaskState.WAITING else None,
    )


def provision(
    database: Database,
    document: Provisioning,
    operations: Registry | None = None,
    max_task_request_bytes: int = DEFAULT_MAX_TASK_REQUEST_BYTES,
    harnesses: Catalog | None = None,
) -> None:
    """Host-owner administration, intentionally separate from authenticated agent routes.

    `harnesses` is the installed harness catalog, when the caller has loaded one; harness
    grants are then checked against it (ADR-033).
    """
    database.check_version()
    installed = operations or Registry()
    for rule in (*document.permissions, *document.platform):
        if rule.operation.startswith("harness:"):
            check_harness_grants(harnesses, (rule.operation,), required=False)
        elif rule.operation.startswith("mail:"):
            # Mail grants name addresses (ADR-034); recipients resolve when mail is sent.
            continue
        elif rule.operation.startswith(("repo:", "http:")):
            # Repository aliases are host configuration of the vcs operations (ADR-037); an
            # `http:<upstream>` grant names an egress upstream of the host's configuration
            # (ADR-043).
            continue
        elif rule.operation.startswith("board:"):
            # Board grants name an action of the message board (board 3).
            continue
        elif rule.operation.startswith("claims:"):
            # Claims grants name an action on artifact claims (ADR-044).
            continue
        elif rule.operation.startswith(OBJECTIVE_GRANT_PREFIX):
            # Objective grants name an action on objectives (ADR-045).
            continue
        elif rule.operation.startswith(RECORD_GRANT_PREFIX):
            # Collections are supervisor documents; a grant may precede its collection.
            continue
        elif rule.operation not in KERNEL_RIGHTS and rule.operation not in installed:
            raise Fault(
                "operation_not_installed", "Policy names an operation that is not installed"
            )
        if rule.approve and rule.operation not in installed:
            raise Fault("invalid_approve", "Only installed operations take approve rights")
    for entry in document.approvals.entries:
        if entry.operation not in installed:
            raise Fault(
                "operation_not_installed", "Approval rules name an operation that is not installed"
            )
    client: DBOSClient | None = None
    disabled: list[str] = []
    try:
        with database.engine.begin() as conn, borrow(conn) as tx:
            # Services/humans first, then logical agents whose runtime FK must exist.
            for principal in sorted(document.principals, key=lambda p: p.kind == "agent"):
                old = (
                    conn.exec_driver_sql(
                        "SELECT * FROM principals WHERE principal_id=?", (principal.principal_id,)
                    )
                    .mappings()
                    .first()
                )
                if old is None and mailbox_address(conn, principal.principal_id):
                    raise Fault(
                        "principal_conflict",
                        "Principal ID equals an agent group or pool mail address",
                        409,
                    )
                immutable = ("kind", "auth_kind", "issuer", "subject", "runtime_id")
                if old and any(old[key] != getattr(principal, key) for key in immutable):
                    raise Fault(
                        "identity_immutable",
                        "Provision a new principal instead of reassigning identity",
                    )
                if principal.disabled and (old is None or not old["disabled"]):
                    disabled.append(principal.principal_id)
                conn.exec_driver_sql(
                    "INSERT INTO principals VALUES (?,?,?,?,?,?,?) ON CONFLICT(principal_id) "
                    "DO UPDATE SET disabled=excluded.disabled",
                    (
                        principal.principal_id,
                        principal.kind,
                        int(principal.disabled),
                        principal.auth_kind,
                        principal.issuer,
                        principal.subject,
                        principal.runtime_id,
                    ),
                )
            # This is an explicit replacement of current policy, never task provenance/grants.
            conn.exec_driver_sql("DELETE FROM policies")
            policy_groups: tuple[tuple[bool, tuple[Permission | ObjectPermission, ...]], ...] = (
                (False, (*document.permissions, *document.object_permissions)),
                (True, (*document.platform, *document.object_platform)),
            )
            for platform, policies in policy_groups:
                for permission in policies:
                    subject = "platform" if platform else permission.principal_id
                    if platform and permission.principal_id != "platform":
                        raise Fault("invalid_platform_policy", "Platform policy must name platform")
                    if not platform:
                        row = conn.exec_driver_sql(
                            "SELECT 1 FROM principals WHERE principal_id=?", (subject,)
                        ).first()
                        if not row:
                            raise Fault("unknown_principal", "Policy principal is not provisioned")
                    modes = (
                        permission.modes
                        if isinstance(permission, Permission)
                        else ("allow", "delegate")
                        if permission.delegate
                        else ("allow",)
                    )
                    for mode in modes:
                        conn.exec_driver_sql(
                            "INSERT INTO policies VALUES (?,?,?,?,?)",
                            (
                                subject,
                                object_key(permission.object)
                                if isinstance(permission, ObjectPermission)
                                else permission.namespace,
                                permission.operation,
                                mode,
                                permission.expires_at.timestamp(),
                            ),
                        )
            # Host approval rules are replaced like policy and versioned by their digest.
            conn.exec_driver_sql("DELETE FROM approval_rules")
            for entry in document.approvals.entries:
                conn.exec_driver_sql(
                    "INSERT INTO approval_rules VALUES (?,?,?)",
                    (entry.namespace, entry.operation, entry.model_dump_json()),
                )
            conn.exec_driver_sql(
                "INSERT INTO service_meta VALUES ('approval_rules_digest',?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (document.approvals.digest,),
            )
            conn.exec_driver_sql("DELETE FROM host_budget_limits")
            for budget in document.host_budgets:
                if not conn.exec_driver_sql(
                    "SELECT 1 FROM principals WHERE principal_id=?", (budget.principal_id,)
                ).first():
                    raise Fault("unknown_principal", "Budget principal is not provisioned")
                conn.exec_driver_sql(
                    "INSERT INTO host_budget_limits VALUES (?,?,?,?,?)",
                    (
                        budget.principal_id,
                        budget.namespace,
                        budget.tool_milliseconds,
                        budget.output_bytes,
                        budget.concurrent_operations,
                    ),
                )
            install_triggers(
                conn, document.triggers, installed, now(), max_task_request_bytes, harnesses
            )
            revision = (
                int(
                    conn.exec_driver_sql(
                        "SELECT value FROM service_meta WHERE name='policy_revision'"
                    ).scalar_one()
                )
                + 1
            )
            conn.exec_driver_sql(
                "UPDATE service_meta SET value=? WHERE name='policy_revision'", (str(revision),)
            )
            tx.append_event(
                namespace="kernel.authority",
                event_type="policy.updated",
                producer_id="host-admin",
                correlation_id=f"policy-{revision}",
                at=now(),
                payload={"revision": revision, "approval_rules_digest": document.approvals.digest},
            )
            pending = conn.exec_driver_sql(
                "SELECT b.task_id FROM task_bindings b JOIN tasks t USING(task_id) "
                "WHERE t.state NOT IN ('succeeded','failed','cancelled')"
            ).fetchall()
            if pending:
                client = DBOSClient(system_database_url=database.url, use_listen_notify=False)
                # Disabling a supervisor is a kill switch: its unfinished tasks are cancelled
                # now, by the host owner, not left to fail at their next authority check.
                for name in disabled:
                    for task_id, namespace in conn.exec_driver_sql(
                        "SELECT b.task_id,b.namespace FROM task_bindings b JOIN tasks t "
                        "USING(task_id) WHERE b.supervisor_id=? "
                        "AND t.state NOT IN ('succeeded','failed','cancelled')",
                        (name,),
                    ).fetchall():
                        record_signal(
                            conn,
                            tx,
                            client,
                            str(task_id),
                            str(namespace),
                            "host-admin",
                            f"{DISABLED_REQUEST_PREFIX}{revision}",
                            "cancel",
                        )
                for row in pending:
                    client.send_in_transaction(
                        conn,
                        workflow_id(row[0]),
                        "policy",
                        topic="control",
                        idempotency_key=f"policy:{revision}:{row[0]}",
                    )
    finally:
        if client:
            client.destroy()


def record_signal(
    conn: sa.Connection,
    tx: KernelTransaction,
    client: DBOSClient,
    task_id: str,
    namespace: str,
    principal: str,
    request_id: str,
    kind: str,
    *,
    children: Callable[[str], None] | None = None,
) -> None:
    """Record a cancel or resume in the caller's transaction (see `Kernel.signal`).

    `children` cancels a coordinator's children; provisioning, which has no kernel,
    passes none (the coordinator's own runtime then cancels them)."""
    task = tx.get_task(task_id)
    previous = conn.exec_driver_sql(
        "SELECT kind FROM control_requests WHERE task_id=? AND request_id=?",
        (task_id, request_id),
    ).first()
    if previous:
        if previous[0] != kind:
            raise Fault("request_conflict", "Control request ID was used for another action", 409)
        return
    if task.state in TERMINAL:
        if kind == "cancel":
            return
        raise Fault("task_terminal", "A terminal task cannot be resumed", 409)
    at = now()
    profile = for_runtime(task.runtime_id)
    # The run's runtime principal sends any dead-letter notice that settling causes.
    runtime = conn.exec_driver_sql(
        "SELECT runtime_id FROM task_bindings WHERE task_id=?", (task_id,)
    ).scalar()
    runtime = str(runtime or principal)
    if (
        kind == "cancel"
        and task.state is TaskState.RUNNING
        and not profile.owns_children
        and task.lease is not None
        and at >= task.lease.expires_at
    ):
        # An interrupted attempt nothing will resume before its runtime runs again (for
        # example under a disabled supervisor): fence it now, as recovery would. Its calls
        # are failed or left to reconcile; a task with nothing unresolved is queued again.
        conn.exec_driver_sql(
            "UPDATE effect_scopes SET state='unknown' WHERE task_id=? AND state='running'",
            (task_id,),
        )
        task = tx.recover_task(task_id, expected_revision=task.revision, at=at)
        mailbox.settle(conn, tx, task_id, task.state.value, runtime, at)
    # An agent run waiting for approval has no attempt to stop (ADR-036 slice 4), and a
    # queued task has none yet: no runtime needs to see the cancel first.
    idle = task.state in {TaskState.QUEUED, TaskState.SUSPENDED} or (
        profile.workflow == AGENT_RUN_WORKFLOW and task.state is TaskState.WAITING
    )
    if (
        kind == "cancel"
        # Recovery above may already have failed it (an effect left to reconcile).
        and task.state not in TERMINAL
        and (
            idle
            or (
                not profile.runtime_cancels
                and not (profile.runtime_cancels_running and task.state is TaskState.RUNNING)
            )
        )
    ):
        tx.change_task(
            task_id,
            TaskState.CANCELLED,
            expected_revision=task.revision,
            lease_id=task.lease.lease_id if task.lease else None,
            at=at,
        )
        mailbox.settle(conn, tx, task_id, TaskState.CANCELLED.value, runtime, at)
    event = tx.append_event(
        namespace=namespace,
        event_type=f"{kind}.{task_id}",
        producer_id=principal,
        correlation_id=request_id,
        task_id=task_id,
        at=at,
    )
    conn.exec_driver_sql(
        "INSERT INTO control_requests VALUES (?,?,?,?)",
        (task_id, request_id, kind, event.cursor),
    )
    client.send_in_transaction(
        conn,
        workflow_id(task_id),
        kind,
        topic="control",
        idempotency_key=f"control:{task_id}:{request_id}",
    )
    if kind == "cancel":
        # ADR-036: a cancelled task's pending approval request is withdrawn.
        withdraw(conn, tx, task_id, principal, at)
    if kind == "cancel" and profile.owns_children and children is not None:
        children(task_id)


class Kernel:
    def __init__(
        self,
        database: Database,
        auth: IdentityProvider,
        fault: Callable[[str], None] = lambda stage: None,
        host: Host | None = None,
        operations: Registry | None = None,
        session: AgentSession | None = None,
        workers: Workers | None = None,
        max_task_request_bytes: int = DEFAULT_MAX_TASK_REQUEST_BYTES,
        harnesses: Harnesses | None = None,
        run_preview_bytes: int = 2048,
    ) -> None:
        self.database, self.auth, self.fault = database, auth, fault
        # Where per-call endpoints for confined workers listen (`cardea.service.loopback`):
        # the helper's dedicated address under host execution, else 127.0.0.1.
        self.endpoint_host = loopback.DEFAULT_HOST
        self.max_task_request_bytes = max_task_request_bytes
        self.run_preview_bytes = run_preview_bytes
        self.host = host
        self.operations = operations or Registry(handlers={})
        # Built-in record operations (ADR-034), bound to this store.
        self.records = Records(database)
        self.board = Board(database)
        # Built-in claims on artifacts (ADR-044), bound to this store.
        self.artifact_claims = ArtifactClaims(database)
        # Built-in objective operations (ADR-045), bound to this store.
        self.objectives = Objectives(database, self.operations)
        self.recent_runs = context_sources.RecentRuns(database)
        # Installed agent harnesses (ADR-033). A lone `session` is the ADR-027 configuration,
        # served as the implicit `claude-sdk` entry so there is one code path.
        if harnesses is None and session is not None:
            harnesses = Harnesses.single(session)
        self.harnesses = harnesses
        # Confined operation workers under host-owner profiles (ADR-028).
        self.workers = workers
        self._mirrors: mirror.MirrorRefresher | None = None
        # Concurrent agent sessions; each holds a model session and its tool endpoint.
        self.session_limit = 1
        # Attempt observability (heartbeat, harness output bounds, per-attempt files).
        self.attempt_logging = AttemptLogging()
        # Tool-call timeout handed to harnesses and the per-attempt in-flight cap.
        self.agent_tools = AgentTools()
        # Inbound event intake bounds for event triggers (ADR-035).
        self.event_triggers = EventTriggers()
        # What may leave the host (ADR-037 decision 4); unset refuses every check.
        self.content_gate: ContentGateConfig | None = None
        # Settled receipts exported as OTel spans (ADR-041); unset, or unavailable, is off.
        self.receipt_export: ReceiptExport | None = None
        # Host-owner rules that flag command records (ADR-042), compiled at start.
        self.command_rules: tuple[commands.Rule, ...] = ()
        # Per-principal secrets and bindings (ADR-043). Unset, every call keeps choosing its
        # key the way it did before bindings existed.
        self.credentials: Credentials | None = None
        # HTTP upstreams the tool endpoint's egress route may call for agents (ADR-043).
        self.egress: Egress | None = None
        # What model calls in flight may still cost, held against each run's budget (ADR-043).
        self.budget_holds = call_records.Holds()
        # Set once this process has launched DBOS (`Runtime.launch`); readiness reports it.
        self.workflows_launched = False
        # Unfinished tasks of a profile whose adapters are missing could never recover.
        missing: tuple[tuple[str, str, Callable[[Profile], bool]], ...] = (
            (
                "host_required_for_recovery",
                "Enable the host adapter to recover unfinished tasks",
                lambda p: host is None and p.requires_host,
            ),
            (
                "session_required_for_recovery",
                "Configure the agent session to recover unfinished agent runs",
                lambda p: p.requires_session and harnesses is None,
            ),
        )
        with database.engine.begin() as conn:
            # The incident agent-task profile was removed (ADR-032); its tasks cannot resume.
            if conn.exec_driver_sql(
                "SELECT 1 FROM tasks WHERE state NOT IN ('succeeded','failed','cancelled') "
                "AND json_extract(snapshot,'$.runtime_id')='incident-agent-v1' LIMIT 1"
            ).first():
                raise Fault(
                    "retired_profile",
                    "Cancel unfinished incident agent tasks with the previous release first",
                    503,
                )
            for code, message, unavailable in missing:
                blocked = runtime_ids(unavailable)
                if (
                    blocked
                    and conn.exec_driver_sql(
                        "SELECT 1 FROM tasks WHERE state NOT IN ('succeeded','failed','cancelled') "
                        "AND json_extract(snapshot,'$.runtime_id') IN "
                        f"({','.join('?' * len(blocked))}) LIMIT 1",
                        blocked,
                    ).first()
                ):
                    raise Fault(code, message, 503)
        self.client = DBOSClient(system_database_url=database.url, use_listen_notify=False)
        with database.engine.begin() as conn:
            self.runtime_id = auth.runtime_proof().resolve(conn)
            if Policy(conn).principal(self.runtime_id)["kind"] != "service":
                raise Fault(
                    "runtime_binding",
                    "Kernel runtime requires a provisioned service principal",
                    500,
                )

    def submit(
        self, proof: Proof, request: TaskRequest, *, delegation: tuple[str, int] | None = None
    ) -> TaskView:
        from cardea.service.delegation import authorize_child

        profile = self._precheck(request, delegation)
        with self.database.engine.begin() as conn, borrow(conn) as tx:
            supervisor = proof.resolve(conn)
            if delegation is not None:
                if not isinstance(request, BaseHostTaskRequest):
                    raise Fault("delegation_binding", "Unsupported child profile")
                supervisor = authorize_child(
                    conn, supervisor, self.runtime_id, delegation[0], delegation[1], request
                )
            result = self._admit(conn, tx, supervisor, request, profile, delegation)
        self.fault("admission.after_commit")
        return result

    def schedule(self, proof: Proof, spec: TriggerSpec) -> dict[str, str]:
        """A supervisor installs or updates its own trigger (ADR-029).

        The caller must be the trigger's supervisor and hold `tasks.schedule` in the
        namespace. The template must pass admission against the caller's live ceiling now;
        every slot still re-runs full admission, so later revocation stops it.
        """
        from cardea.service.schedule import slot_key
        from cardea.service.triggers import upsert

        with self.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            if spec.supervisor_id != principal:
                raise Fault("trigger_supervisor", "Supervisors schedule only their own work", 403)
            if spec.event is not None:
                # Their signing secret is a host-owner file (ADR-035).
                raise Fault(
                    "event_trigger_host_owned", "Event triggers are installed by provisioning"
                )
            request = spec.request(f"{spec.trigger_id}.{slot_key(now())}")
            policy = Policy(conn)
            policy.require(principal, request.namespace, "tasks.schedule")
            policy.require("platform", request.namespace, "tasks.schedule")
            self._precheck(request, None)
            policy.admission(principal, request, self.runtime_id)
            kind = upsert(
                conn,
                spec,
                self.operations,
                now(),
                managed_by="supervisor",
                max_task_request_bytes=self.max_task_request_bytes,
                harnesses=self.harnesses,
            )
        return {"trigger_id": spec.trigger_id, "change": kind}

    def unschedule(self, proof: Proof, trigger_id: str) -> dict[str, str]:
        from cardea.service.triggers import remove

        with self.database.engine.begin() as conn:
            principal = proof.resolve(conn)
            row = (
                conn.exec_driver_sql(
                    "SELECT supervisor_id,managed_by,removed FROM triggers WHERE trigger_id=?",
                    (trigger_id,),
                )
                .mappings()
                .first()
            )
            if row is None or row["supervisor_id"] != principal:
                raise Fault("trigger_not_found", "No accessible trigger", 404)
            if row["managed_by"] != "supervisor":
                raise Fault(
                    "trigger_owner",
                    "Host- and group-owned triggers change only through provisioning or "
                    "their group manifest",
                    409,
                )
            if not row["removed"]:
                remove(conn, trigger_id, now())
        return {"trigger_id": trigger_id, "change": "removed"}

    def admit_scheduled(
        self,
        conn: sa.Connection,
        tx: KernelTransaction,
        supervisor: str,
        request: TaskRequest,
        provenance: dict[str, str],
    ) -> TaskView:
        """Trigger admission (ADR-024) inside the caller's transaction.

        The scheduler holds no credential of the supervisor. It authenticates as this
        kernel's runtime service, and the host-owner-installed trigger names the
        supervisor. Every check of `submit`, including `policy.admission` against the
        supervisor's live ceiling, still runs; nothing here widens authority.
        """
        if request.parent_task_id:
            raise Fault("delegation_binding", "Triggers cannot admit child tasks")
        profile = self._precheck(request, None)
        if self.auth.runtime_proof().resolve(conn) != self.runtime_id:
            raise Fault("runtime_binding", "Scheduler is not the installed kernel runtime", 500)
        return self._admit(conn, tx, supervisor, request, profile, None, provenance)

    # Confined operations (ADR-028)

    def executor_record(self, name: str) -> dict[str, JsonValue] | None:
        """Installed profile an operation runs under; refuses one the host lacks."""
        executor = self.operations.get(name).cardea.executor
        if executor is None:
            return None
        if self.workers is None:
            raise Fault(
                "worker_profile_not_installed", "Confined workers are not enabled on this host", 409
            )
        timeout = self.operations.get(name).cardea.timeout_seconds
        record = self.workers.require(executor.profile, executor.worker, timeout)
        then = self.second_phase(name)
        if then is not None:
            # The second phase is pinned with the first: a changed profile is a new run.
            record["then"] = self.workers.require(then.profile, then.worker, timeout)
        return record

    def second_phase(self, name: str) -> FollowOn | None:
        """The operation's second phase, unless it is optional and the host lacks it."""
        executor = self.operations.get(name).cardea.executor
        then = executor.then if executor is not None else None
        if then is None or self.workers is None:
            return then
        if then.optional and not self.workers.offers(then.profile, then.worker):
            return None
        return then

    def queue_allowance(self, name: str) -> float:
        """Seconds an operation may wait for a confined-worker slot before it runs (ADR-028)."""
        executor = self.operations.get(name).cardea.executor
        if executor is None or self.workers is None:
            return 0.0
        return self.workers.queue_allowance(executor.profile)

    def reconciler(self, name: str) -> Reconciler | None:
        if name in RECORD_OPERATIONS:
            return self.records.reconciler(name)
        if name in BOARD_OPERATIONS:
            return self.board.reconciler(name)
        if name in CLAIMS_OPERATIONS:
            return self.artifact_claims.reconciler(name)
        if name in OBJECTIVE_OPERATIONS:
            return self.objectives.reconciler(name)
        if name in APPROVAL_OPERATIONS:
            return approval_requests.decide_reconciler(self)
        binding = self.operations.get(name).cardea
        if binding.reconciler is None and binding.max_artifact_bytes:
            # The output is stored with the artifacts: its presence settles the call.
            return artifacts.reconciler(self.database)
        if binding.executor is not None and binding.reconciler is not None:
            # A confined operation's reconciler runs in its worker, with the worker's
            # credential: the service process holds none (ADR-037).
            self.executor_record(name)
            assert self.workers is not None
            return confined_reconciler(
                self.workers, binding.executor, binding.reconciler, binding.timeout_seconds
            )
        reconciler = self.operations.reconciler(name)
        if reconciler is None:
            return None

        async def reconcile(
            arguments: dict[str, JsonValue], context: OperationContext
        ) -> Reconciliation:
            # The key the call itself used: its name is in the receipt (ADR-043).
            bound = replace(context, read_credential=self._secret_reader(context))
            return await reconciler(arguments, bound)

        return reconcile

    def handler(self, name: str) -> Handler:
        if name in RECORD_OPERATIONS:
            return self.records.handler(name)
        if name in BOARD_OPERATIONS:
            return self._gated(self.board.handler(name), name)
        if name in CLAIMS_OPERATIONS:
            return self.artifact_claims.handler(name)
        if name in OBJECTIVE_OPERATIONS:
            return self.objectives.handler(name)
        if name == context_sources.RECENT:
            return self.recent_runs.handler
        if name in APPROVAL_OPERATIONS:
            return approval_requests.decide_handler(self)
        if name == mirror.REFRESH:
            if self._mirrors is None:
                host = self.workers.host if self.workers is not None else None
                self._mirrors = mirror.MirrorRefresher(host)
            return cast(Handler, mirror.refresh_handler(self._mirrors))
        descriptor = self.operations.get(name)
        executor = descriptor.cardea.executor
        if executor is None:
            return self._gated(self.operations.handler(name), name)
        self.executor_record(name)
        assert self.workers is not None
        if self._mirrors is None:
            self._mirrors = mirror.MirrorRefresher(self.workers.host)
        refresher = self._mirrors
        handler = confined_handler(
            self.workers,
            executor.model_copy(update={"then": self.second_phase(name)}),
            descriptor.cardea.timeout_seconds,
            self.worker_watch,
            self._artifact_store(descriptor.cardea.max_artifact_bytes),
            gate=lambda context: content_gate.GateEndpoint(
                self.database, self.content_gate, context, self.endpoint_host
            ),
            on_rejected=mirror.lazy(refresher, name),
        )
        return mirror.after(refresher, name, mirror.retry_hint(refresher, name, handler))

    def _artifact_store(self, limit: int) -> StoreArtifacts | None:
        """Where a confined operation's artifacts go: task-owned objects (ADR-037)."""
        if not limit:
            return None

        def keep(context: OperationContext, output: dict[str, Any], raw: object) -> dict[str, Any]:
            try:
                decoded = artifacts.decode(raw, limit)
                return artifacts.store(self.database, context, output, decoded, self.runtime_id)
            except artifacts.ArtifactRefused as refused:
                # Nothing was stored; the call reconciles as not applied.
                raise WorkerFailed("artifact_refused", "invalid_output", refused.summary) from None

        return keep

    def _gated(self, handler: Handler, name: str) -> Handler:
        """Hand an in-process installed operation the kernel's content gate and its role's
        call count (ADR-039)."""

        async def gated(
            arguments: dict[str, JsonValue], context: OperationContext
        ) -> dict[str, JsonValue]:
            check = partial(content_gate.enforce, self.database, self.content_gate, context)
            count = partial(replies.count_calls, self.database, context, name)
            return await handler(
                arguments,
                replace(
                    context,
                    check_content=check,
                    count_calls=count,
                    read_credential=self._secret_reader(context),
                    read_tool_credential=self._tool_secret_reader(context),
                ),
            )

        return gated

    def _secret_reader(self, context: OperationContext) -> Callable[[], str] | None:
        """How an in-process operation reads the kernel secret its binding chose (ADR-043)."""
        credentials, name = self.credentials, context.credential
        if credentials is None or name is None:
            return None

        def read() -> str:
            try:
                return credentials.read(name).value
            except Fault as unreadable:
                raise OperationRejected(unreadable.message, "credential_unavailable") from None

        return read

    def _tool_secret_reader(self, context: OperationContext) -> Callable[[str], str | None] | None:
        """How an in-process operation reads the secret bound to `tool:<name>` for its caller
        (ADR-047). The identity is the task's own, never an argument."""
        credentials = self.credentials
        if credentials is None:
            return None

        def read(name: str) -> str | None:
            try:
                with self.database.read() as conn:
                    chosen = credentials.resolve(conn, context.task_id, f"tool:{name}")
                if chosen is None:
                    return None
                return credentials.read(chosen.secret).value
            except Fault as unreadable:
                raise OperationRejected(unreadable.message, "credential_unavailable") from None

        return read

    def worker_watch(self, task_id: str, lease_id: str) -> str | None:
        """Why a running confined worker must stop now, if it must."""
        with self.database.read() as conn:
            row = conn.exec_driver_sql(
                "SELECT snapshot FROM tasks WHERE task_id=?", (task_id,)
            ).first()
            cancelled = conn.exec_driver_sql(
                "SELECT 1 FROM control_requests WHERE task_id=? AND kind='cancel' LIMIT 1",
                (task_id,),
            ).first()
        if cancelled is not None:
            return "cancel_requested"
        task = Task.model_validate_json(row[0]) if row is not None else None
        if (
            task is None
            or task.state is not TaskState.RUNNING
            or task.lease is None
            or task.lease.lease_id != lease_id
            or now() >= task.lease.expires_at
        ):
            return "lease_lost"
        return None

    def reap_workers(self, task_id: str) -> None:
        """Stop and clean up confined workers of a task's interrupted operations."""
        if self.workers is None:
            return
        with self.database.read() as conn:
            rows = conn.exec_driver_sql(
                "SELECT receipt_id FROM operations WHERE task_id=? "
                "AND state IN ('running','outcome_unknown') "
                "AND json_extract(snapshot,'$.request.arguments.executor') IS NOT NULL",
                (task_id,),
            ).fetchall()
        for (receipt_id,) in rows:
            # A second phase first: it holds the first phase's workspace.
            self.workers.reap(job_id("then", str(receipt_id)))
            self.workers.reap(job_id("operation", str(receipt_id)))

    @property
    def session(self) -> AgentSession | None:
        """The default harness; None when agent runs are not configured."""
        return self.harnesses.get(self.harnesses.default) if self.harnesses else None

    @session.setter
    def session(self, harness: AgentSession | None) -> None:
        # A lone session is the ADR-027 configuration: the implicit `claude-sdk` entry.
        self.harnesses = Harnesses.single(harness) if harness is not None else None

    def selection(self, request: AgentRunRequest) -> tuple[str, str]:
        """The `(harness, model)` an agent run uses now, checked against the registry and
        the run's grants (ADR-033)."""
        if self.harnesses is None:
            raise Fault("agent_disabled", "Agent runs require a configured agent session", 503)
        harness, model = self.harnesses.resolve(request.namespace, request.harness, request.model)
        self.harnesses.check_grant(harness, request.grants)
        return harness, model

    def harness_for(self, request: AgentRunRequest) -> AgentSession:
        harnesses = self.harnesses
        harness, _ = self.selection(request)
        assert harnesses is not None
        return harnesses.get(harness)

    def _precheck(self, request: TaskRequest, delegation: tuple[str, int] | None) -> Profile:
        profile = for_request(request)
        check_size(request, self.max_task_request_bytes)
        self.operations.check_grants(request.grants)
        check_harness_grants(self.harnesses, request.grants)
        if isinstance(request, OperationTaskRequest):
            descriptor = self.operations.get(request.operation)
            if request.operation in BUILTIN:
                raise Fault(
                    "builtin_operation", "Built-in mailbox operations run in agent runs", 422
                )
            if not set(descriptor.cardea.requires) <= set(request.grants):
                raise Fault("task_grant_denied", "Operation requires additional explicit grants")
            self.operations.validate_arguments(request.operation, request.arguments)
            self.executor_record(request.operation)
        is_host = isinstance(request, BaseHostTaskRequest)
        if request.parent_task_id and (is_host or profile.owns_children) and delegation is None:
            raise Fault("delegation_binding", "Child admission requires a bound peer request")
        if profile.requires_session and self.session is None:
            raise Fault("agent_disabled", "Agent runs require a configured agent session", 503)
        if isinstance(request, AgentRunRequest):
            for name in request.operations:
                self.executor_record(name)
            for call in request.context:
                check_context(self.operations, call.operation)
                self.operations.validate_arguments(call.operation, call.arguments)
                self.executor_record(call.operation)
            harness = self.harness_for(request)
            if isinstance(harness, ConfinedAgentSession):
                harness.check(request.workspace is not None)
        if profile.requires_host and self.host is None:
            raise Fault(
                "unsupported_host", f"{profile.runtime_id} requires the installed host", 503
            )
        return profile

    def _admit(
        self,
        conn: sa.Connection,
        tx: KernelTransaction,
        supervisor: str,
        request: TaskRequest,
        profile: Profile,
        delegation: tuple[str, int] | None,
        provenance: dict[str, str] | None = None,
    ) -> TaskView:
        policy = Policy(conn)
        digest = request.digest(supervisor)
        existing = conn.exec_driver_sql(
            "SELECT task_id,request_digest FROM task_bindings "
            "WHERE supervisor_id=? AND request_id=?",
            (supervisor, request.request_id),
        ).first()
        if existing:
            policy.access(supervisor, existing[0], "tasks.inspect")
            if existing[1] != digest:
                raise Fault("request_conflict", "Request ID already has different arguments", 409)
            return view(conn, existing[0])
        if request.parent_task_id and delegation is None:
            ancestor = request.parent_task_id
            for _ in range(32):
                parent_task = tx.get_task(ancestor)
                if for_runtime(parent_task.runtime_id).owns_children:
                    raise Fault("delegation_binding", "Use the installed peer admission path")
                if not parent_task.parent_task_id:
                    break
                ancestor = parent_task.parent_task_id
            else:
                raise Fault("invalid_provenance", "Ancestor chain exceeds the supported bound")
        policy.admission(supervisor, request, self.runtime_id)
        from cardea.service.groups import check_member

        check_member(conn, supervisor, request)
        if profile.reserves_host_budget:
            host_budget.available(conn, supervisor, request.namespace, reserve=True)
        if (
            isinstance(request, HostObjectTaskRequest)
            and len(tx.read_object(request.input_object)) > 16384
        ):
            raise Fault("input_too_large", "Host input exceeds 16384 bytes", 413)
        active = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM tasks WHERE state NOT IN ('succeeded','failed','cancelled')"
        ).scalar_one()
        if active >= 100:
            raise Fault("capacity_exceeded", "M1 profile permits at most 100 active tasks", 429)
        task_id = "task-" + uuid4().hex
        at = now()
        # An agent run that may wait for approval covers the wait in its deadline (ADR-036).
        seconds = request.timeout_seconds
        if isinstance(request, AgentRunRequest):
            seconds += request.approval_wait_seconds or 0
        task = Task(
            task_id=task_id,
            agent_id=request.agent_id,
            objective=request.objective,
            runtime_id=profile.runtime_id,
            verifier_id=profile.verifier_id,
            capability_ids=(f"grant-{task_id}",),
            budget_account_id=f"budget-{task_id}",
            parent_task_id=request.parent_task_id,
            limits=BudgetLimits.model_validate(
                UNLIMITED
                | profile.limits(request)
                | {
                    "deadline": min(
                        at + timedelta(seconds=seconds),
                        tx.get_task(request.parent_task_id).limits.deadline,
                    )
                    if request.parent_task_id
                    else at + timedelta(seconds=seconds)
                }
            ),
            created_at=at,
            updated_at=at,
        )
        tx.submit_task(task)
        conn.exec_driver_sql(
            "INSERT INTO task_bindings VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                supervisor,
                request.agent_id,
                self.runtime_id,
                request.namespace,
                request.request_id,
                digest,
                request.model_dump_json(),
                json.dumps(request.grants),
                tx.latest_cursor(),
                request.parent_task_id,
            ),
        )
        # A group member's run reserves against its group and pool spend (ADR-034 5.3).
        spend.reserve(conn, request, task_id, at)
        if delegation is not None:
            conn.exec_driver_sql(
                "INSERT INTO delegation_links VALUES (?,?,?,?)",
                (delegation[0], delegation[1], task_id, request.request_id),
            )
        if isinstance(request, DelegationTaskRequest):
            for child in request.children:
                peer = policy.principal(child.agent_id)
                if peer["kind"] != "agent" or peer["runtime_id"] != self.runtime_id:
                    raise Fault("peer_binding", "Peer is not installed in this trust domain")
        # Provenance is immutable; this event contains IDs/digest, never identity proofs.
        tx.append_event(
            namespace="kernel.authority",
            event_type="task.bound",
            producer_id=supervisor,
            correlation_id=task_id,
            task_id=task_id,
            at=at,
            payload={
                "supervisor": supervisor,
                "runtime": self.runtime_id,
                "request_digest": digest,
                "schema_version": "0.2",
                **(provenance or {}),
            },
        )
        options: EnqueueOptions = {
            "workflow_name": profile.workflow,
            "queue_name": profile.queue,
            "workflow_id": workflow_id(task_id),
        }
        self.client.enqueue_in_transaction(
            conn, options, task_id, request.wait_for_event, task.limits.deadline.timestamp()
        )
        self.fault("admission.before_commit")
        return view(conn, task_id)

    def inspect(self, proof: Proof, task_id: str) -> TaskView:
        with self.database.read() as conn:
            principal = proof.resolve(conn)
            Policy(conn).access(principal, task_id, "tasks.inspect")
            return view(conn, task_id)

    def control(self, proof: Proof, task_id: str, signal: Signal, kind: str) -> TaskView:
        operation = "tasks.cancel" if kind == "cancel" else "tasks.resume"
        with self.database.engine.begin() as conn, borrow(conn) as tx:
            principal = proof.resolve(conn)
            binding = Policy(conn).access(principal, task_id, operation)
            self.signal(
                conn, tx, task_id, str(binding["namespace"]), principal, signal.request_id, kind
            )
            self.fault("control.before_commit")
            result = view(conn, task_id)
        self.fault("control.after_commit")
        return result

    def signal(
        self,
        conn: sa.Connection,
        tx: KernelTransaction,
        task_id: str,
        namespace: str,
        principal: str,
        request_id: str,
        kind: str,
    ) -> None:
        """Record a cancel or resume in the caller's transaction, exactly as
        `tasks.cancel`/`tasks.resume` do. Authority is the caller's to check; the kernel
        also uses it to cancel a draining group member's run (ADR-034 decision 1.5)."""
        from cardea.service.delegation import cancel_children

        record_signal(
            conn,
            tx,
            self.client,
            task_id,
            namespace,
            principal,
            request_id,
            kind,
            children=lambda parent: cancel_children(self, conn, parent),
        )

    def close(self) -> None:
        self.client.destroy()
