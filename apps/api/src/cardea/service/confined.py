"""Confined execution of installed operations and agent sessions (ADR-028).

A confined worker is a separate process that the root helper starts under a host-owner
profile (systemd transient unit + bubblewrap). Its arguments arrive on stdin as JSON and its
result leaves on stdout as JSON. The kernel keeps intent, receipt and settlement exactly as
for in-process operations; this module only maps a worker's life onto handler outcomes:

- the helper refused before its no-relaunch fence: ``OperationRejected`` (nothing started);
- the worker finished with ``{"output": ...}``: the handler's result, checked as usual;
- the worker reported ``{"rejected": ...}``: ``OperationRejected`` from trusted worker code;
- anything else once started (memory cap, wall time, crash, unknown start): ``WorkerFailed``;
- cancellation or lease loss while running: ``WorkerStopped`` after stop and cleanup.

A profile may limit how many of its workers run at once. A call that cannot get a slot
before its deadline is refused before anything starts.
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import JsonValue

from cardea.hosts import launcher
from cardea.hosts.debian import WorkerHost
from cardea.runtime import activity as activities
from cardea.runtime.harness import HarnessRequest, HarnessResult
from cardea.service.database import Fault
from cardea.service.operations import (
    ConfinedExecutor,
    FollowOn,
    Handler,
    OperationContext,
    OperationRejected,
    Reconciler,
    Reconciliation,
)

log = logging.getLogger(__name__)
# How often the kernel reads the helper's installed worker profiles again.
PROFILES_REFRESH_SECONDS = 60.0
POLL_SECONDS = 0.25
# Queue wait for a profile slot when the helper reports none (older helpers).
DEFAULT_QUEUE_TIMEOUT_SECONDS = 600
# systemd unit results that identify an enforced limit.
LIMIT_RESULTS = {"oom-kill": "worker_memory_limit", "timeout": "worker_timeout"}
Watch = Callable[[], str | None]
# Whether whoever asked for the call has given up on it (an agent's MCP client disconnected
# or sent a cancellation). Set by the caller's context; checked only while the call waits
# for a slot, so a worker that already started always finishes and settles.
abandoned: ContextVar[Callable[[], bool] | None] = ContextVar("cardea_abandoned", default=None)


class WorkerFailed(Exception):
    """The worker started, or may have started, and produced no result.

    ``reason`` and ``summary`` are bounded, sanitized descriptions for receipts and agents.
    ``tail`` is the end of what the worker printed, scrubbed, for the kernel log only.
    """

    def __init__(
        self,
        code: str,
        reason: str = "worker_exit",
        summary: str = "",
        tail: tuple[str, ...] = (),
    ) -> None:
        super().__init__(code)
        self.code, self.reason, self.summary = code, reason, summary or code
        self.tail = tail


def log_failure(failed: WorkerFailed, **extra: Any) -> None:
    """Log a failed worker's code, reason and summary, then its scrubbed tail (kernel log only)."""
    log.warning(
        "confined worker failed: %s (%s: %s)",
        failed.code,
        failed.reason,
        failed.summary,
        extra={**extra, "code": failed.code, "reason": failed.reason},
    )
    for line in failed.tail:
        log.warning("confined worker output: %s", line, extra={**extra, "stream": "worker"})


class WorkerNotStarted(OperationRejected):
    """The helper refused the job, or it was stopped before it started: nothing ran."""


class CallAbandoned(WorkerNotStarted):
    """The caller gave up while the call waited for a slot; it was withdrawn and nothing ran."""


class ExecutorBusy(OperationRejected):
    """No slot of the worker profile freed up within its queue timeout: nothing ran."""


class WorkerStopped(WorkerFailed):
    """Cardea stopped a running worker because of cancellation or a lost lease."""

    def __init__(self, code: str) -> None:
        super().__init__(code, "worker_exit", f"stopped by Cardea: {code}")


def job_id(kind: str, key: str) -> str:
    """Deterministic helper job: recovery can find it, and the helper refuses a replay."""
    return hashlib.sha256(f"cardea-{kind}:{key}".encode()).hexdigest()[:32]


def _word(value: object) -> str:
    """A systemd property value reduced to a short safe token."""
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(value))[:32] or "unknown"


def _result(status: dict[str, Any]) -> dict[str, Any]:
    """The worker's output; a worker may not return artifacts unless its call keeps them."""
    output, artifacts = _document(status)
    if artifacts is not None:
        raise WorkerFailed("worker_output_invalid", "invalid_output", "unexpected artifacts")
    return output


TAIL_LINES = 20
TAIL_BYTES = 4096
# A worker-reported handler message (operation_worker), logged, never put on a receipt.
MESSAGE_CHARS = 512


def _tail(status: dict[str, Any]) -> tuple[str, ...]:
    """The last lines a failed worker printed (its stderr shares the output file), scrubbed."""
    try:
        output = base64.b64decode(str(status.get("output", "")), validate=True)
    except (ValueError, binascii.Error):
        return ()
    text = output[-TAIL_BYTES:].decode(errors="replace")
    lines = [line for line in text.splitlines() if line.strip()][-TAIL_LINES:]
    return tuple(activities.scrub(line) for line in lines)


def _credential_not_loaded(status: dict[str, Any]) -> bool:
    """bwrap could not bind the unit's LoadCredential file: systemd never created it."""
    try:
        output = base64.b64decode(str(status.get("output", "")), validate=True)
    except (ValueError, binascii.Error):
        return False
    return b"bwrap: Can't find source path /run/credentials/" in output[:4096]


def _document(status: dict[str, Any]) -> tuple[dict[str, Any], object | None]:
    """The worker's output and, if it returned any, its raw artifacts (ADR-037)."""
    result = status.get("result")
    if result in LIMIT_RESULTS:
        code = LIMIT_RESULTS[str(result)]
        raise WorkerFailed(
            code,
            "timeout" if code == "worker_timeout" else "worker_exit",
            f"stopped by its profile limit (systemd result {_word(result)})",
        )
    if result != "success" or str(status.get("exit_status")) != "0":
        if _credential_not_loaded(status):
            raise WorkerFailed(
                "credential_not_loaded",
                "worker_exit",
                "systemd did not load the profile's credential: check that the credential "
                "file exists and that / is shared (findmnt -o PROPAGATION /)",
            )
        raise WorkerFailed(
            "worker_failed",
            "worker_exit",
            f"exit status {_word(status.get('exit_status'))}, systemd result {_word(result)}",
            tail=_tail(status),
        )
    try:
        document = json.loads(base64.b64decode(str(status.get("output", "")), validate=True))
    except (ValueError, binascii.Error):
        raise WorkerFailed(
            "worker_output_invalid", "invalid_output", "output is not JSON"
        ) from None
    if isinstance(document, dict) and set(document) in ({"rejected"}, {"rejected", "code"}):
        given = document.get("code")
        if isinstance(given, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", given):
            raise OperationRejected(str(document["rejected"])[:256], given)
        raise OperationRejected(str(document["rejected"])[:256])
    if isinstance(document, dict) and set(document) == {"error"}:
        # The worker caught an exception and described it (operation_worker): no stderr.
        error = document["error"] if isinstance(document["error"], dict) else {}
        kind = error.get("type")
        kind = kind if isinstance(kind, str) and re.fullmatch(r"[A-Za-z_][\w.]{0,63}", kind) else ""
        http = error.get("status")
        message = error.get("message")
        tail = (
            (activities.scrub(" ".join(message[:MESSAGE_CHARS].split())),)
            if isinstance(message, str) and message.strip()
            else ()
        )
        if type(http) is int and 100 <= http <= 599:
            raise WorkerFailed(
                "worker_error", "upstream_http_error", f"{kind} (HTTP {http})", tail=tail
            )
        raise WorkerFailed("worker_error", "error", kind or "handler error", tail=tail)
    if (
        isinstance(document, dict)
        and set(document) in ({"output"}, {"output", "artifacts"})
        and isinstance(document["output"], dict)
    ):
        return document["output"], document.get("artifacts")
    raise WorkerFailed("worker_output_invalid")


class Workers:
    """Kernel-side view of the helper's installed profiles and confined jobs."""

    def __init__(self, host: WorkerHost) -> None:
        self.host = host
        self._installed: dict[str, Any] | None = None
        self._installed_at = 0.0
        # Per-profile slots. Threading, not asyncio: each attempt runs its own event loop.
        self._slots: dict[str, threading.BoundedSemaphore] = {}
        self._slots_lock = threading.Lock()

    def installed(self) -> dict[str, Any]:
        # Profiles are root-owned host configuration. They are read again every
        # PROFILES_REFRESH_SECONDS, so a host owner's change takes effect without a restart;
        # a failed read keeps the last good copy.
        stale = time.monotonic() - self._installed_at >= PROFILES_REFRESH_SECONDS
        if self._installed is None or stale:
            try:
                self._installed = self.host.profiles()
                self._installed_at = time.monotonic()
            except Fault:
                log.warning("worker profiles unavailable", exc_info=True)
                if self._installed is None:
                    return {"profiles": {}, "workers": {}}
        return self._installed

    def require(
        self, profile: str, worker: str, timeout_seconds: int | None = None
    ) -> dict[str, JsonValue]:
        """The intent's executor record, or a refusal when the host lacks the profile.

        An operation may run as long as its profile's `wall_seconds` and no longer (ADR-023
        amendment, 2026-11-16): a longer timeout is refused before anything starts.
        """
        installed = self.installed()
        entry = installed.get("profiles", {}).get(profile)
        if entry is None or profile not in installed.get("workers", {}).get(worker, ()):
            raise Fault(
                "worker_profile_not_installed",
                "The host owner has not installed this worker profile",
                409,
            )
        wall = entry.get("wall_seconds")
        if timeout_seconds is not None and isinstance(wall, int) and timeout_seconds > wall:
            raise Fault(
                "operation_timeout_exceeds_profile",
                f"The operation's {timeout_seconds} s timeout exceeds its profile's "
                f"{wall} s wall time",
                409,
            )
        return {"profile": profile, "worker": worker, "profile_sha256": str(entry.get("sha256"))}

    def offers(self, profile: str, worker: str) -> bool:
        """Whether the host has installed this worker under this profile."""
        installed = self.installed()
        return profile in installed.get("profiles", {}) and profile in installed.get(
            "workers", {}
        ).get(worker, ())

    def _slot(self, profile: str) -> threading.BoundedSemaphore | None:
        limit = self.installed().get("profiles", {}).get(profile, {}).get("concurrency")
        if not isinstance(limit, int) or limit < 1:
            return None
        with self._slots_lock:
            return self._slots.setdefault(profile, threading.BoundedSemaphore(limit))

    async def _acquire(
        self, slot: threading.BoundedSemaphore, deadline: float, watch: Watch | None
    ) -> None:
        """Wait for a free slot without blocking the loop; nothing has started yet."""
        gone = abandoned.get()
        while not slot.acquire(blocking=False):
            if gone is not None and gone():
                raise CallAbandoned("the caller gave up while it waited for a slot; nothing ran")
            if time.time() >= deadline:
                raise ExecutorBusy("no free slot in this worker profile; nothing ran, retry later")
            reason = await asyncio.to_thread(watch) if watch is not None else None
            if reason:
                raise WorkerNotStarted(f"stopped before it started: {reason}")
            await asyncio.sleep(POLL_SECONDS)

    def keys_cache_by_agent(self, profile: str) -> bool:
        """Whether the profile keeps a cache for each agent principal (ADR-042): a job of it
        names the principal to the helper."""
        entry = self.installed().get("profiles", {}).get(profile, {})
        return entry.get("cache_per_agent") is True

    def queue_timeout(self, profile: str) -> float:
        value = self.installed().get("profiles", {}).get(profile, {}).get("queue_timeout_seconds")
        return (
            float(value) if isinstance(value, int) and value > 0 else DEFAULT_QUEUE_TIMEOUT_SECONDS
        )

    def queue_allowance(self, profile: str) -> float:
        """How long a call may wait for a slot of this profile; 0 when it never waits."""
        return self.queue_timeout(profile) if self._slot(profile) is not None else 0.0

    def reap(self, job: str) -> None:
        """Stop the whole unit, then retire and delete its staging. Safe to repeat."""
        try:
            self.host.stop(job)
        except Fault:
            log.warning("confined worker stop failed", exc_info=True, extra={"job": job})
            return  # Cleanup refuses an unconfirmed stop; a later reap retries.
        try:
            self.host.cleanup(job)
        except Fault:
            log.warning("confined worker cleanup failed", exc_info=True, extra={"job": job})

    async def run(
        self,
        job: str,
        payload: dict[str, Any],
        *,
        profile: str,
        worker: str,
        deadline: float,
        watch: Watch | None = None,
        timeout_seconds: float | None = None,
        inputs: list[dict[str, str]] | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        """Wait for a profile slot, run, and return the worker's output."""
        status = await self.status_of(
            job,
            payload,
            profile=profile,
            worker=worker,
            deadline=deadline,
            watch=watch,
            timeout_seconds=timeout_seconds,
            inputs=inputs,
            agent=agent,
        )
        return _result(status)

    async def status_of(
        self,
        job: str,
        payload: dict[str, Any],
        *,
        profile: str,
        worker: str,
        deadline: float,
        watch: Watch | None = None,
        timeout_seconds: float | None = None,
        inputs: list[dict[str, str]] | None = None,
        workspace_from: str | None = None,
        keep: bool = False,
        agent: str | None = None,
    ) -> dict[str, Any]:
        """Wait for a profile slot (bounded by the profile's queue timeout), then run.

        ``deadline`` is the absolute limit; ``timeout_seconds`` bounds execution only and
        starts once the worker has a slot, so queueing never eats an operation's time.

        ``keep`` leaves a worker that finished in place (its workspace with it) for a
        second phase that names it as ``workspace_from``; the caller then reaps it.
        """
        slot = self._slot(profile)
        if slot is not None:
            await self._acquire(
                slot, min(deadline, time.time() + self.queue_timeout(profile)), watch
            )
        try:
            if timeout_seconds is not None:
                deadline = min(deadline, time.time() + timeout_seconds)
            return await self._run(
                job, payload, profile, worker, deadline, watch, inputs, workspace_from, keep, agent
            )
        finally:
            if slot is not None:
                slot.release()

    async def _run(
        self,
        job: str,
        payload: dict[str, Any],
        profile: str,
        worker: str,
        deadline: float,
        watch: Watch | None,
        inputs: list[dict[str, str]] | None = None,
        workspace_from: str | None = None,
        keep: bool = False,
        agent: str | None = None,
    ) -> dict[str, Any]:
        content = json.dumps(payload, separators=(",", ":")).encode()
        # Only hosts that stage inputs are asked to: other hosts keep their signature.
        extra: dict[str, Any] = {"inputs": inputs} if inputs else {}
        if workspace_from is not None:
            extra["workspace_from"] = workspace_from
        if agent is not None:
            extra["agent"] = agent
        try:
            await asyncio.to_thread(
                partial(self.host.start_confined, **extra), job, content, deadline, profile, worker
            )
        except Fault as error:
            if error.code == "host_rejected" and error.message.endswith(": host_mount_propagation"):
                raise WorkerNotStarted(
                    "the host's / or /run mount is not shared, so systemd cannot give the "
                    "worker its credential; run `mount --make-rshared /` or reboot the host",
                    "host_mount_propagation",
                ) from None
            if error.code == "host_rejected":
                raise WorkerNotStarted(f"helper refused the job: {error.message}") from None
            # The helper may have passed its fence before failing: treat as started.
            await asyncio.to_thread(self.reap, job)
            raise WorkerFailed("worker_start_unknown", summary="helper start failed") from None
        try:
            while True:
                try:
                    status = await asyncio.to_thread(self.host.status, job)
                except Fault:
                    raise WorkerFailed(
                        "worker_status_unknown", summary="worker status unavailable"
                    ) from None
                if status.get("state") == "finished":
                    break
                reason = await asyncio.to_thread(watch) if watch is not None else None
                if reason:
                    raise WorkerStopped(reason)
                await asyncio.sleep(POLL_SECONDS)
        except BaseException:
            # Cancellation, timeout, lease loss or an unknown state: stop the process tree.
            await asyncio.to_thread(self.reap, job)
            raise
        if not keep:
            await asyncio.to_thread(self.reap, job)
        return status


StoreArtifacts = Callable[[OperationContext, dict[str, Any], object], dict[str, Any]]
# Staged inputs a confined job may carry (ADR-037); the helper's profile cap applies too.
MAX_STAGED_BYTES = 16 * 1048576
MAX_STAGED_FILES = 8


def stage_inputs(
    context: OperationContext,
) -> tuple[dict[str, dict[str, JsonValue]], list[dict[str, str]]]:
    """A job's staged inputs: the manifest the worker checks (pointer to file index,
    SHA-256 and size) and the files the helper writes. Never recorded anywhere."""
    items = sorted(context.inputs.items())
    if len(items) > MAX_STAGED_FILES or sum(len(d) for _, d in items) > MAX_STAGED_BYTES:
        raise OperationRejected(
            "The call's inputs exceed what a worker may take", "input_too_large"
        )
    manifest: dict[str, dict[str, JsonValue]] = {}
    files: list[dict[str, str]] = []
    for index, (pointer, data) in enumerate(items):
        digest = hashlib.sha256(data).hexdigest()
        manifest[pointer] = {"file": str(index), "sha256": digest, "bytes": len(data)}
        files.append({"sha256": digest, "data": base64.b64encode(data).decode()})
    return manifest, files


def job_document(
    arguments: dict[str, JsonValue], context: OperationContext, entry: str | None
) -> dict[str, Any]:
    """What a confined operation worker reads on stdin."""
    return {
        **({"entry": entry} if entry is not None else {}),
        "arguments": arguments,
        "context": {
            "task_id": context.task_id,
            "namespace": context.namespace,
            "receipt_id": context.receipt_id,
            "deadline": context.deadline.isoformat(),
            "effect_key": context.effect_key,
            "agent_id": context.agent_id,
            "idempotency_context": context.idempotency_context,
            "slot_time": context.slot_time,
            "group": context.group,
            # The profile credential the host's bindings chose (ADR-043), by name only.
            **({"credential": context.credential} if context.credential else {}),
            **(
                {"evidence": {k: list(v) for k, v in context.evidence.items()}}
                if context.evidence
                else {}
            ),
            # The repository's live path claims, read by the kernel at dispatch (ADR-044).
            **({"claims": dict(context.claims)} if context.claims is not None else {}),
        },
    }


def confined_reconciler(
    workers: "Workers", executor: ConfinedExecutor, entry: str, timeout_seconds: int
) -> Reconciler:
    """A reconciler whose code runs in the operation's confined worker (ADR-037).

    It reads the destination with the worker's own credential, so the service process
    never holds one. Each pass is a new job: reconciling may repeat, and only reads.
    """

    async def reconcile(
        arguments: dict[str, JsonValue], context: OperationContext
    ) -> Reconciliation:
        # Reconciliation runs after the call's deadline; it gets its own.
        deadline = time.time() + timeout_seconds
        output = await workers.run(
            job_id("reconcile", f"{context.receipt_id}:{uuid.uuid4().hex}"),
            {**job_document(arguments, context, entry), "reconcile": True},
            profile=executor.profile,
            worker=executor.worker,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )
        applied = output.get("applied")
        observed = output.get("output")
        if type(applied) is not bool or (observed is not None and not isinstance(observed, dict)):
            raise WorkerFailed("worker_output_invalid", "invalid_output", "not a reconciliation")
        return Reconciliation(applied=applied, output=observed if applied else None)

    return reconcile


def confined_handler(
    workers: Workers,
    executor: ConfinedExecutor,
    timeout_seconds: int,
    watch: Callable[[str, str], str | None],
    store_artifacts: StoreArtifacts | None = None,
    gate: Callable[[OperationContext], Any] | None = None,
    on_rejected: Callable[[dict[str, JsonValue], OperationRejected], Awaitable[bool]] | None = None,
) -> Handler:
    """A handler with the in-process signature whose code runs in a confined worker.

    With `store_artifacts`, the worker may return artifacts beside its output; they are
    stored as kernel objects and the output carries their references (ADR-037).

    `gate` opens the call's content-gate callback (ADR-037), a context manager with `url`,
    `token` and the `refusal` it recorded, handed to the worker as its `check_content`.

    The context's group and staged inputs go to the worker too (`stage_inputs`, ADR-037).
    """

    async def run(arguments: dict[str, JsonValue], context: OperationContext) -> Any:
        try:
            return await _gated(arguments, context, "")
        except OperationRejected as rejected:
            # `on_rejected` may repair the cause (a stale mirror) and ask for one more run,
            # under another helper job: the first one's id is spent.
            if on_rejected is None or not await on_rejected(arguments, rejected):
                raise
        return await _gated(arguments, context, ":again")

    async def _gated(
        arguments: dict[str, JsonValue], context: OperationContext, attempt: str
    ) -> Any:
        if gate is None:
            return await _run(arguments, context, None, attempt)
        with gate(context) as endpoint:
            try:
                output = await _run(
                    arguments, context, {"url": endpoint.url, "token": endpoint.token}, attempt
                )
            except OperationRejected:
                if endpoint.refusal is not None:
                    # The kernel's own refusal, with what it must redact, not the worker's.
                    raise endpoint.refusal from None
                raise
            if endpoint.refusal is not None:
                # Refused, yet the worker reports success: it may have sent the content.
                raise WorkerFailed(
                    "content_refusal_ignored",
                    "error",
                    "the worker continued after the content gate refused",
                )
            return output

    async def _run(
        arguments: dict[str, JsonValue],
        context: OperationContext,
        callback: dict[str, str] | None,
        attempt: str,
    ) -> Any:
        manifest, staged = stage_inputs(context)
        payload = job_document(arguments, context, None)
        if callback is not None:
            payload["context"]["content_gate"] = callback
        if manifest:
            payload["context"]["inputs"] = manifest
        first = job_id("operation", context.receipt_id + attempt)
        status = await workers.status_of(
            first,
            payload,
            profile=executor.profile,
            worker=executor.worker,
            deadline=context.deadline.timestamp(),
            timeout_seconds=timeout_seconds,
            watch=lambda: watch(context.task_id, context.lease_id),
            inputs=staged,
            keep=executor.then is not None,
        )
        if executor.then is None:
            return await _finish(context, status, None)
        try:
            return await _finish(
                context,
                status,
                await _second(arguments, context, executor.then, status, first, attempt),
            )
        finally:
            # The first phase's workspace lives until the second phase is done with it.
            await asyncio.to_thread(workers.reap, first)

    async def _second(
        arguments: dict[str, JsonValue],
        context: OperationContext,
        then: FollowOn,
        status: dict[str, Any],
        first: str,
        attempt: str,
    ) -> dict[str, Any] | None:
        """The second phase's status, when the first worker asked for one (`next`)."""
        output, _ = _document(status)
        if "next" not in output:
            return None
        payload = job_document(arguments, context, None)
        payload["context"]["previous"] = output
        remaining = context.deadline.timestamp() - time.time()
        return await workers.status_of(
            job_id("then", context.receipt_id + attempt),
            payload,
            profile=then.profile,
            worker=then.worker,
            deadline=context.deadline.timestamp(),
            timeout_seconds=max(1.0, min(float(timeout_seconds), remaining)),
            watch=lambda: watch(context.task_id, context.lease_id),
            workspace_from=first,
        )

    async def _finish(
        context: OperationContext, first: dict[str, Any], second: dict[str, Any] | None
    ) -> Any:
        """The call's result: the last phase's output, with every phase's artifacts."""
        status = second if second is not None else first
        output, artifacts = _document(status)
        if "next" in output:
            # Asked for a phase that was not run: never report a half-finished call.
            raise WorkerFailed("worker_output_invalid", "invalid_output", "unfinished phases")
        if second is not None:
            earlier = _document(first)[1]
            if earlier is not None:
                if not isinstance(earlier, dict) or not isinstance(artifacts or {}, dict):
                    raise WorkerFailed("worker_output_invalid", "invalid_output", "artifacts")
                artifacts = {**earlier, **(artifacts if isinstance(artifacts, dict) else {})}
        if store_artifacts is None:
            if artifacts is not None:
                raise WorkerFailed(
                    "worker_output_invalid", "invalid_output", "unexpected artifacts"
                )
            return output
        if artifacts is None:
            return output
        return await asyncio.to_thread(store_artifacts, context, output, artifacts)

    return run


class ConfinedAgentSession:
    """Runs one agent session inside a confined worker (ADR-028).

    The worker holds the session's only credential (loaded by systemd from the profile),
    reaches the model API through the profile's proxy and Cardea's loopback tool endpoint,
    and sees neither the Cardea store nor the service's configuration.

    A run with a workspace may run under another profile and worker (`workspace`, ADR-042):
    one sized to run the repository's own checks, whose unit has a private loopback.
    """

    def __init__(
        self,
        workers: Workers,
        profile: str,
        worker: str,
        model: str | None,
        *,
        settings: dict[str, Any] | None = None,
        requires_tool_listing: bool = False,
        workspace: tuple[str, str] | None = None,
    ) -> None:
        self.workers, self.profile, self.worker, self.model = workers, profile, worker, model
        # Non-secret harness settings from the registry (ADR-033), checked by the worker.
        self.settings = settings
        self.requires_tool_listing = requires_tool_listing
        self.workspace = workspace

    def selected(self, workspace: bool) -> tuple[str, str]:
        """The profile and worker a run runs under: the workspace pair, if it has a workspace
        and the harness names one."""
        if workspace and self.workspace is not None:
            return self.workspace
        return self.profile, self.worker

    def check(self, workspace: bool = False) -> None:
        self.workers.require(*self.selected(workspace))

    def endpoint_socket(self, job_key: str, workspace: bool) -> Path | None:
        """Where the run's tool endpoint must listen on a Unix socket, or None for TCP.

        A unit under the `workspace` network policy has no route to the endpoint's address;
        the host helper binds this socket into it (ADR-042). The name is the job's own, which
        is how the helper finds it."""
        profile, _ = self.selected(workspace)
        network = self.workers.installed().get("profiles", {}).get(profile, {}).get("network", {})
        if network.get("policy") != "workspace":
            return None
        return launcher.endpoint_socket(self.job(job_key))

    def holds_subscription(self, workspace: bool = False) -> bool:
        """Whether the profile the run uses loads a credential: the session's own subscription
        token, which the kernel's model proxy then only passes through (ADR-043). A profile
        that loads none holds no key, and the proxy adds an API key bound to the caller."""
        profile, _ = self.selected(workspace)
        entry = self.workers.installed().get("profiles", {}).get(profile, {})
        return bool(entry.get("credential"))

    @staticmethod
    def job(job_key: str) -> str:
        return job_id("session", job_key)

    def reap(self, job_key: str) -> None:
        self.workers.reap(self.job(job_key))

    async def run(self, request: HarnessRequest) -> HarnessResult:
        job = self.job(request.job_key or request.mcp_token)
        profile, worker = self.selected(request.workspace is not None)
        activity = activities.current()
        # The harness runs inside the worker, so its turns and stderr are not visible here;
        # the unit name ties this attempt to the host's record of the worker.
        activity.event(
            "confined session starting",
            job=job,
            unit=f"cardea-host-{job}.service",
        )
        # The member's memory travels as a staged input file, never in the request document.
        staged: dict[str, Any] = {}
        files: list[dict[str, str]] = []
        if request.memory is not None:
            digest = hashlib.sha256(request.memory).hexdigest()
            staged = {"/memory": {"file": "0", "sha256": digest, "bytes": len(request.memory)}}
            files = [{"sha256": digest, "data": base64.b64encode(request.memory).decode()}]
        try:
            self.check(request.workspace is not None)
            output = await self.workers.run(
                job,
                {
                    "model": request.model or self.model,
                    "request": request.model_dump(
                        mode="json", exclude={"model", "agent_id"}, exclude_none=True
                    ),
                    **({"harness": self.settings} if self.settings is not None else {}),
                    **({"inputs": staged} if staged else {}),
                },
                profile=profile,
                worker=worker,
                deadline=time.time() + max(1.0, request.timeout_seconds),
                inputs=files or None,
                agent=request.agent_id if self.workers.keys_cache_by_agent(profile) else None,
            )
        except Fault as refused:
            activity.event("confined session refused", logging.WARNING, code=refused.code, job=job)
            return HarnessResult.failed(refused.code)
        except ExecutorBusy:
            activity.event("confined session found no free slot", logging.WARNING, job=job)
            return HarnessResult.failed("executor_busy")
        except OperationRejected:
            activity.event("confined session did not start", logging.WARNING, job=job)
            return HarnessResult.failed("worker_not_started")
        except WorkerFailed as failed:
            activity.event(
                "confined session worker failed",
                logging.WARNING,
                code=failed.code,
                reason=failed.summary,
                job=job,
            )
            for line in failed.tail:
                activity.harness_output(line, stream="worker", level=logging.WARNING)
            return HarnessResult.failed(failed.code)
        activity.event("confined session finished", job=job)
        diagnostics = output.get("diagnostics") if isinstance(output, dict) else None
        if isinstance(diagnostics, list):
            # A failed session's own scrubbed log tail; harness_output bounds and scrubs again.
            for line in diagnostics[:TAIL_LINES]:
                activity.harness_output(str(line), stream="worker", level=logging.WARNING)
        try:
            fields = {
                key: output[key]
                for key in (
                    "text",
                    "success",
                    "is_error",
                    "turns",
                    "cost_usd",
                    "failure_reason",
                    "stop_reason",
                    "usage",
                )
                if output.get(key) is not None
            }
            fields.setdefault("text", "")
            if "success" not in fields:
                fields.setdefault("is_error", True)
            if isinstance(fields.get("stop_reason"), str):
                fields["stop_reason"] = fields["stop_reason"][:128]
            return HarnessResult.model_validate(fields)
        except (AttributeError, TypeError, ValueError):
            return HarnessResult.failed("worker_output_invalid")
