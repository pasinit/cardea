"""Single-owner native daemon entry point: private Unix socket, optional TLS 1.3 listener."""

import asyncio
import logging
import os
import socket
import ssl
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from importlib.metadata import version
from uuid import uuid4

import uvicorn
from dbos import DBOS
from starlette.types import ASGIApp

from cardea.hosts import launcher
from cardea.hosts.debian import DebianHost
from cardea.runtime.agent_session import ClaudeAgentSession
from cardea.runtime.harness import Harness
from cardea.runtime.opencode import OpenCodeHarness, Price
from cardea.service import board, commands, journal, mailbox, owner_notice, repositories
from cardea.service import harnesses as registry
from cardea.service.app import create_app
from cardea.service.auth import Authentication, IdentityProvider
from cardea.service.confined import ConfinedAgentSession, Workers
from cardea.service.content_gate import Gate
from cardea.service.credentials import Credentials
from cardea.service.database import Database, Fault, borrow, private_file, service_lock
from cardea.service.host_runtime import HostRuntime
from cardea.service.kernel import Kernel
from cardea.service.logs import configure_logging
from cardea.service.models import (
    CredentialsConfig,
    NetworkListener,
    ReceiptExport,
    ServiceConfig,
    now,
)
from cardea.service.operation_runtime import OperationRuntime
from cardea.service.operations import Registry
from cardea.service.replies import ReplyPoller
from cardea.service.runtime import Runtime

log = logging.getLogger(__name__)


def start_owner_notices(kernel: Kernel) -> None:
    """The owner-notice job (off without the optional email component and its
    `owner_notice` configuration): the kernel mails the owner when an item waits on them."""
    try:
        from cardea_email_ops.owner_notice import build
    except ImportError:
        return
    gate_config = kernel.content_gate

    def allowed(texts: Mapping[str, str]) -> bool:
        # Fails closed: without a content gate nothing leaves the host.
        return gate_config is not None and not Gate.load(gate_config).check(texts=texts)

    sender = build(allowed)
    if sender is None:
        return

    def run() -> None:
        timer = threading.Event()
        while True:
            try:
                owner_notice.notify(kernel.database, sender, now)
            except Exception:
                log.exception("periodic owner notice failed")
            timer.wait(60)

    threading.Thread(target=run, name="cardea-owner-notice", daemon=True).start()


def api_config(app: ASGIApp) -> uvicorn.Config:
    """One set of HTTP limits for every listener; the app's `Bounds` caps bodies."""
    config = uvicorn.Config(
        app,
        log_level="critical",
        access_log=False,
        # Peer addresses and forwarding headers grant nothing; never rewrite them.
        proxy_headers=False,
        ws="none",
        server_header=False,
        timeout_keep_alive=2,
        timeout_graceful_shutdown=5,
        limit_concurrency=64,
        h11_max_incomplete_event_size=32768,
    )
    config.load()
    return config


def tls_context(network: NetworkListener) -> ssl.SSLContext:
    """TLS 1.3-only server context from private files; optional client-CA verification."""
    for path in (network.certificate_file, network.key_file):
        private_file(path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.options |= ssl.OP_NO_COMPRESSION | ssl.OP_NO_TICKET
    try:
        context.load_cert_chain(network.certificate_file, network.key_file)
        if network.client_ca_file:
            context.load_verify_locations(cadata=private_file(network.client_ca_file).decode())
            context.verify_mode = ssl.CERT_REQUIRED
    except (ssl.SSLError, ValueError):
        raise Fault("tls_configuration", "TLS certificate, key or CA is invalid", 500) from None
    return context


def receipt_export(config: ServiceConfig) -> ReceiptExport | None:
    """The export settings the kernel runs with (ADR-041).

    The authorization file fails startup like every other private file. Missing OTel
    packages (a host updated without `uv sync`) only turn export off: export is quality
    monitoring, never a reason for the kernel to stop.
    """
    chosen = config.receipt_export
    if chosen is None:
        return None
    if chosen.authorization_file is not None:
        private_file(chosen.authorization_file)
    try:
        import opentelemetry.exporter.otlp.proto.http.trace_exporter  # noqa: F401
        import opentelemetry.sdk.trace  # noqa: F401
    except ImportError:
        log.error("receipt export off", extra={"code": "receipt_export_unavailable"})
        return None
    return chosen


def bind_network(host: str, port: int) -> socket.socket:
    family = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    listener = socket.create_server((host, port), family=family[0][0], backlog=128)
    listener.setblocking(False)
    return listener


def serve_listeners(
    app: ASGIApp,
    listeners: Sequence[tuple[socket.socket, ssl.SSLContext | None]],
    stop: threading.Event | None = None,
) -> None:
    """Serve one app on several bound sockets; stopping any listener stops them all."""
    servers: list[tuple[uvicorn.Server, socket.socket]] = []
    for listener, context in listeners:
        config = api_config(app)
        # Uvicorn wraps every socket of a server in `config.ssl`; one server per listener.
        config.ssl = context
        servers.append((uvicorn.Server(config), listener))

    async def run() -> None:
        async def together() -> None:
            while not any(server.should_exit for server, _ in servers):
                if stop is not None and stop.is_set():
                    break
                await asyncio.sleep(0.05)
            for server, _ in servers:
                server.should_exit = True

        watcher = asyncio.create_task(together())
        try:
            await asyncio.gather(*(server.serve(sockets=[sock]) for server, sock in servers))
        finally:
            watcher.cancel()

    asyncio.run(run())


def start_harnesses(config: ServiceConfig, workers: Workers | None) -> registry.Harnesses | None:
    """Build the installed agent harnesses (ADR-033), or None when agent runs are off."""
    if config.agent_session is not None:
        chosen = config.agent_session
        if chosen.confined_profile:
            if workers is None:
                raise Fault("unsupported_host", "Confined sessions require the confined host", 503)
            assert chosen.confined_worker is not None
            workspace = (
                (chosen.workspace_profile, chosen.workspace_worker)
                if chosen.workspace_profile and chosen.workspace_worker
                else None
            )
            return registry.Harnesses.single(
                ConfinedAgentSession(
                    workers,
                    chosen.confined_profile,
                    chosen.confined_worker,
                    chosen.model,
                    workspace=workspace,
                ),
                chosen.model,
                price=chosen.price,
                model_proxy=chosen.model_proxy,
                effort=chosen.effort,
            )
        return registry.Harnesses.single(
            ClaudeAgentSession(
                model=chosen.model,
                api_key=private_file(chosen.api_key_file).decode().strip()
                if chosen.api_key_file
                else None,
                oauth_token=private_file(chosen.oauth_token_file).decode().strip()
                if chosen.oauth_token_file
                else None,
                keyless=chosen.model_proxy and chosen.oauth_token_file is None,
            ),
            chosen.model,
            price=chosen.price,
            model_proxy=chosen.model_proxy,
            effort=chosen.effort,
        )
    if config.harnesses_file is None:
        return None

    def claude(entry: registry.HarnessEntry) -> Harness:
        if entry.confined is not None:
            if workers is None:
                raise Fault("unsupported_host", "Confined harnesses require the confined host", 503)
            space = entry.confined.workspace
            return ConfinedAgentSession(
                workers,
                entry.confined.profile,
                entry.confined.worker,
                entry.default_model,
                workspace=(space.profile, space.worker) if space else None,
            )
        if entry.model_proxy and entry.credential is None:
            # No key here: the kernel's model proxy adds the bound one (ADR-043).
            return ClaudeAgentSession(model=entry.default_model, keyless=True)
        assert entry.credential is not None
        secret = private_file(entry.credential.file).decode().strip()
        if entry.credential.kind == "api_key":
            return ClaudeAgentSession(model=entry.default_model, api_key=secret)
        return ClaudeAgentSession(model=entry.default_model, oauth_token=secret)

    def opencode(entry: registry.HarnessEntry) -> Harness:
        assert entry.provider is not None and entry.package.binary is not None
        assert entry.default_model is not None
        prices = {
            model: Price(m.price.input_usd_per_mtok, m.price.output_usd_per_mtok)
            for model, m in entry.models.items()
            if m.price is not None
        }
        if entry.confined is not None:
            if workers is None:
                raise Fault("unsupported_host", "Confined harnesses require the confined host", 503)
            # The worker runs its own pinned binary and holds the credential; it receives
            # only these non-secret settings and checks the pin against its binary.
            return ConfinedAgentSession(
                workers,
                entry.confined.profile,
                entry.confined.worker,
                entry.default_model,
                settings={
                    "kind": "opencode",
                    "base_url": str(entry.provider.base_url),
                    "headers": entry.provider.headers,
                    "default_model": entry.default_model,
                    "prices": {m: [p.input, p.output] for m, p in prices.items()},
                    "sha256": entry.package.sha256,
                },
                requires_tool_listing=True,
            )
        return OpenCodeHarness(
            binary=entry.package.binary,
            base_url=str(entry.provider.base_url),
            headers=entry.provider.headers,
            default_model=entry.default_model,
            prices=prices,
            api_key=private_file(entry.credential.file).decode().strip()
            if entry.credential
            else None,
        )

    return registry.build(
        registry.load(config.harnesses_file),
        {"claude-agent-sdk": claude, "opencode": opencode},
    )


def serve(
    config: ServiceConfig,
    fault: Callable[[str], None] = lambda stage: None,
    identity: Callable[[ServiceConfig], IdentityProvider] = Authentication,
) -> None:
    """Run the daemon. The installed CLI never passes `identity`; only test/dev launchers do."""
    if any(name.startswith("DBOS_") for name in os.environ):
        raise Fault("unsafe_environment", "Remove inherited DBOS environment overrides", 500)
    configure_logging(config.log_level)
    # One repository registry (ADR-037): refuse a host whose package files disagree with it.
    repositories.check()
    with service_lock(config.data_dir):
        database = Database(config.data_dir)
        auth: IdentityProvider | None = None
        kernel: Kernel | None = None
        runtime_launched = False
        exit_code = 1
        try:
            # Explicit initialization/provisioning is required, never implicit identity creation.
            database.check_version()
            # DBOS owns its schema migration; retain a whole-store preflight snapshot.
            # A different runtime release needs an explicit, tested upgrade procedure.
            runtime_version = f"dbos={version('dbos')};workflow=cardea-m1-v1"
            if version("dbos") != "3.0.0":
                raise Fault("unsupported_runtime", "Use the tested DBOS release", 500)
            with database.engine.begin() as conn:
                previous = conn.exec_driver_sql(
                    "SELECT value FROM service_meta WHERE name='runtime_version'"
                ).scalar_one_or_none()
            if previous is not None and previous != runtime_version:
                raise Fault("unsupported_runtime", "Runtime upgrade requires migration", 500)
            if previous is None:
                database.backup(config.data_dir / f"before-runtime-{uuid4().hex}.sqlite3")
            auth = identity(config)
            DBOS(
                config={
                    "name": "cardea-kernel",
                    "system_database_url": database.url,
                    "application_version": "cardea-m1-v1",
                    "executor_id": "cardea-single-host",
                    "enable_otlp": False,
                    "log_level": "ERROR",
                    "use_listen_notify": False,
                    "notification_listener_polling_interval_sec": 0.05,
                }
            )
            host = DebianHost() if config.host_execution else None
            if host:
                host.probe()
            operations = Registry.load(config.operations_dir)
            # Confined workers share the M2 helper; profiles are root-owned (ADR-028).
            workers = Workers(host) if host else None
            harnesses = start_harnesses(config, workers)
            kernel = Kernel(
                database,
                auth,
                fault,
                host=host,
                operations=operations,
                harnesses=harnesses,
                workers=workers,
                max_task_request_bytes=config.max_task_request_bytes,
                run_preview_bytes=config.run_preview_bytes,
            )
            if config.host_execution:
                # Confined workers may reach only this loopback address (ADR-028).
                kernel.endpoint_host = launcher.ENDPOINT_ADDRESS
            kernel.attempt_logging = config.attempt_logging
            kernel.agent_tools = config.agent_tools
            kernel.event_triggers = config.event_triggers
            kernel.content_gate = config.content_gate
            kernel.receipt_export = receipt_export(config)
            kernel.command_rules = commands.compile_rules(config.command_rules)
            proxied = harnesses is not None and any(
                e.model_proxy for e in harnesses.entries.values()
            )
            if config.credentials is not None or proxied:
                # Every secret file must be private and the service's own, or start-up fails.
                # A host whose sessions all keep their own subscription token needs none.
                kernel.credentials = Credentials(config.credentials or CredentialsConfig())
                kernel.credentials.check()
            kernel.egress = config.egress
            if config.agent_session:
                kernel.session_limit = config.agent_session.concurrent_sessions
            elif harnesses is not None:
                kernel.session_limit = harnesses.concurrent_sessions
            runtime = Runtime(kernel)
            runtime_launched = True
            runtime.launch()
            # Mail and record events wake their triggers within a second (journal.Waker).
            threading.Thread(
                target=journal.Waker(kernel).run,
                args=(threading.Event(),),
                name="cardea-journal-wake",
                daemon=True,
            ).start()
            if host:

                def maintain() -> None:
                    timer = threading.Event()
                    while True:
                        # Pending rows stay visible and retry after transient cleanup failure.
                        try:
                            HostRuntime(kernel).cleanup()
                        except Exception:
                            log.exception("periodic host cleanup failed")
                        timer.wait(5)

                threading.Thread(target=maintain, name="cardea-host-cleanup", daemon=True).start()
            if operations.descriptors:

                def reconcile() -> None:
                    timer = threading.Event()
                    while True:
                        # Uncertain effects settle only from observed destination state.
                        try:
                            OperationRuntime(kernel).reconcile_pending()
                            # Leases of runs that ended on another path (ADR-034).
                            with kernel.database.engine.begin() as conn, borrow(conn) as tx:
                                mailbox.sweep(conn, tx, kernel.runtime_id, now())
                            board.archive_due(kernel.database, now())
                        except Exception:
                            log.exception("periodic reconciliation failed")
                        timer.wait(30)

                threading.Thread(target=reconcile, name="cardea-reconcile", daemon=True).start()
            start_owner_notices(kernel)
            poller = ReplyPoller(kernel)
            if poller.names():

                def poll_replies() -> None:
                    # Replies to effects, polled from their destination (ADR-039); each
                    # operation keeps its own interval, so this only wakes to check.
                    timer = threading.Event()
                    while True:
                        try:
                            poller.poll()
                        except Exception:
                            log.exception("periodic reply poll failed")
                        timer.wait(30)

                threading.Thread(target=poll_replies, name="cardea-replies", daemon=True).start()
            with database.engine.begin() as conn:
                conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO service_meta(name,value) VALUES('runtime_version',?)",
                    (runtime_version,),
                )
            path = config.data_dir / "kernel.sock"
            if path.exists() or path.is_symlink():
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise Fault("unsafe_socket", "Refusing to replace a non-owned socket", 500)
                path.unlink()
            listeners: list[tuple[socket.socket, ssl.SSLContext | None]] = []
            try:
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listeners.append((listener, None))
                listener.bind(str(path))
                os.chmod(path, 0o600)
                listener.listen(128)
                if config.network:
                    # Validate certificate files before binding; no plaintext fallback.
                    context = tls_context(config.network)
                    network = bind_network(config.network.host, config.network.port)
                    listeners.append((network, context))
                serve_listeners(create_app(kernel, config.max_request_bytes), listeners)
                exit_code = 0
            finally:
                for sock, _ in listeners:
                    sock.close()
        except BaseException as error:
            if runtime_launched:
                # `os._exit` below discards the exception, so this is the only record of why
                # the service stopped (for example a TLS file that is not private).
                if isinstance(error, Fault):
                    log.critical("service stopped: %s", error.code, extra={"code": error.code})
                else:
                    log.critical("service stopped: %s", type(error).__name__, exc_info=True)
            raise
        finally:
            if runtime_launched:
                # DBOS 3's synchronous executor shutdown does not join active workflows.
                # This entry point owns the process: retain the lock until OS termination.
                # Uvicorn has drained requests; SQLite rolls back any uncommitted phase.
                # Never let a surviving worker outlive the exclusive store owner.
                os._exit(exit_code)
            DBOS.destroy(destroy_registry=True)
            if kernel:
                kernel.close()
            if auth:
                auth.close()
            database.close()
