"""Per-principal credential bindings: which secret pays for one call (ADR-043).

The host owner names secrets (`ServiceConfig.credentials.secrets`) and binds them to purposes
for principals. For one call the most specific binding wins: the agent, then its pool, its
group, the supervisor the task is bound to, the namespace, and finally a default. Identity is
what the kernel already knows (the task binding and the member table), never a call argument.

Resolving yields only a secret's name. Reading it is a separate step taken by the model proxy,
the egress route and in-process operations, in the kernel; a confined operation's worker reads
its own profile's credential by the name the kernel passes. A binding selects which key is used
for a call the caller may already make; it never grants anything.
"""

from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa

from cardea.service.database import Fault, private_file
from cardea.service.models import (
    SELECTORS,
    CredentialBinding,
    CredentialsConfig,
    FileSecret,
    WorkerSecret,
)

# `vcs:review` asks for its own binding first and then the `vcs` one (ADR-043 decision 5).
FALLBACKS = {"vcs:review": ("vcs:review", "vcs")}


def purposes(purpose: str) -> tuple[str, ...]:
    """The purposes to ask for, in order, when a call declares `purpose`."""
    return FALLBACKS.get(purpose, (purpose,))


@dataclass(frozen=True)
class Identity:
    """Who a call is for, as the kernel knows it."""

    agent: str
    supervisor: str
    namespace: str
    group: str | None = None
    # `<group>.<pool>`, the address mail and the vcs configuration use.
    pool: str | None = None


@dataclass(frozen=True)
class Chosen:
    """The binding that applied: the purpose it matched and the secret it names."""

    purpose: str
    secret: str
    # Which selector matched (`agent`, `pool`, ...), for diagnostics.
    selector: str


@dataclass(frozen=True)
class Material:
    """A secret read for one call. `repr` never shows the value."""

    value: str
    kind: Literal["api_key"] = "api_key"

    def __repr__(self) -> str:
        return f"Material(kind={self.kind!r}, value=<redacted>)"


def identity_of(conn: sa.Connection, task_id: str) -> Identity:
    """The identity of a task's calls: its agent and supervisor from the task binding, and its
    group and pool from the member table."""
    row = conn.exec_driver_sql(
        "SELECT agent_id,supervisor_id,namespace FROM task_bindings WHERE task_id=?", (task_id,)
    ).first()
    if row is None:
        raise Fault("task_not_found", "No accessible authenticated task", 404)
    agent, supervisor, namespace = str(row[0]), str(row[1]), str(row[2])
    member = conn.exec_driver_sql(
        "SELECT group_name,pool FROM group_members WHERE principal_id=? AND namespace=?",
        (agent, namespace),
    ).first()
    group = str(member[0]) if member is not None else None
    pool = f"{member[0]}.{member[1]}" if member is not None else None
    return Identity(agent, supervisor, namespace, group, pool)


def _matches(binding: CredentialBinding, identity: Identity) -> bool:
    name, value = binding.selector
    wanted: dict[str, str | None] = {
        "agent": identity.agent,
        "pool": f"{identity.namespace}/{identity.pool}" if identity.pool else None,
        "group": f"{identity.namespace}/{identity.group}" if identity.group else None,
        "supervisor": identity.supervisor,
        "namespace": identity.namespace,
    }
    return True if name == "default" else wanted[name] == value


class Credentials:
    """The host's secrets and bindings, resolved per call."""

    def __init__(self, config: CredentialsConfig) -> None:
        self.config = config

    def check(self) -> None:
        """Every secret file must be private, owned by the service and readable (start-up)."""
        for name, secret in self.config.secrets.items():
            if isinstance(secret, FileSecret):
                try:
                    private_file(secret.file)
                except (OSError, Fault):
                    raise Fault(
                        "credential_unavailable",
                        f"The secret {name} is not a private file of the service",
                        500,
                    ) from None

    def choose(self, identity: Identity, *asked: str) -> Chosen | None:
        """The binding for the first purpose that has one, most specific selector first."""
        for purpose in asked:
            candidates = [b for b in self.config.bindings if b.purpose == purpose]
            for selector in SELECTORS:
                for binding in candidates:
                    if binding.selector[0] == selector and _matches(binding, identity):
                        return Chosen(purpose, binding.secret, selector)
        return None

    def resolve(self, conn: sa.Connection, task_id: str, *asked: str) -> Chosen | None:
        """`choose` for a task's own identity (decision 2)."""
        return self.choose(identity_of(conn, task_id), *asked)

    def operation_credential(self, chosen: Chosen | None) -> str | None:
        """What an operation's context carries: a worker-profile credential's name, or the
        name of a kernel secret for an in-process handler to read."""
        if chosen is None:
            return None
        secret = self.config.secrets[chosen.secret]
        return secret.name if isinstance(secret, WorkerSecret) else chosen.secret

    def read(self, name: str) -> Material:
        """A kernel secret's value, from its private file, for one call."""
        secret = self.config.secrets.get(name)
        if not isinstance(secret, FileSecret):
            raise Fault("credential_unavailable", f"The secret {name} is not a kernel secret", 503)
        try:
            value = private_file(secret.file).decode().strip()
        except (OSError, UnicodeDecodeError, Fault):
            raise Fault(
                "credential_unavailable", f"The secret {name} cannot be read", 503
            ) from None
        if not value:
            raise Fault("credential_unavailable", f"The secret {name} is empty", 503)
        return Material(value, secret.kind)
