"""A collection's turn configuration (ADR-046): whose turn it is on a record, as data.

The kernel tracks whose turn it is on a record (`waiting_on`, `waiting_since` in its data),
moves it when events it already records happen, reminds whoever's turn it is, and keeps the
owner's queue. Every name involved comes from this block, applied with the collection:
* the turn values;
* the states in which the turn moves and is shown;
* the operations that move it, and how;
* the pools to remind;
* the value that means the group's owner.

The kernel holds no role, collection, operation or title of its own. Nothing here grants
authority: the block only says which data fields the kernel writes when events happen.

`TurnSpec.check` validates the block against its collection (states, schema fields) at
apply time; the model validates what it can on its own.
"""

import re
from collections.abc import Collection, Mapping
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, JsonValue, field_validator, model_validator

from cardea.kernel.models import OperationName
from cardea.service.models import Record
from cardea.service.record_states import StateName

# A turn value or a pool name: a lower-case identifier, like a pool or role name.
TurnValue = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
FieldName = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]
# The data fields the kernel writes for every turn.
TURN_FIELDS = ("waiting_on", "waiting_since")
MAX_VALUES = 16
MAX_MATCH = 8


class TurnSpecError(ValueError):
    """A turn block that does not fit its collection."""


class EventMatch(Record):
    """One operation, and exact values its arguments must hold (RFC 6901 pointers, ADR-029)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: OperationName
    match: Annotated[dict[str, JsonValue], Field(max_length=MAX_MATCH)] = {}

    @field_validator("match")
    @classmethod
    def pointers(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        for pointer in value:
            if not pointer.startswith("/") or len(pointer) > 256:
                raise ValueError("match keys are RFC 6901 pointers such as /event")
        return value


class Restart(Record):
    """A transition into `to` that cites one of `cites` restarts the chain (a repoint)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    to: StateName
    cites: Annotated[tuple[OperationName, ...], Field(min_length=1, max_length=8)]


class ChainSpec(Record):
    """An ordered approval chain, as GitHub's required reviews.

    `start` operations put the turn on the first required approver and clear approvals.
    An `approve` event by an approver that is required and has not approved adds it to
    `approved_field`; the turn goes to the next required approver that has not approved,
    or to `on_complete` when none is left. A `request_changes` event removes the
    requester's approval and gives the turn to `on_changes`. An approver is named by
    `approver`: `pool_suffix` is the last segment of the caller's pool name. Only values in
    `approvers` (default: every value of the turn) may approve or be required; others the
    item lists in `required_field`, or a caller whose pool is not among them, are ignored.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    required_field: FieldName
    default_required: Annotated[tuple[TurnValue, ...], Field(min_length=1, max_length=8)]
    approvers: Annotated[tuple[TurnValue, ...], Field(min_length=1, max_length=8)] | None = None
    approved_field: FieldName
    approver: Literal["pool_suffix"] = "pool_suffix"
    start: Annotated[tuple[OperationName, ...], Field(max_length=8)] = ()
    approve: EventMatch
    request_changes: EventMatch
    on_changes: TurnValue
    on_complete: TurnValue
    restart: Restart | None = None

    def operations(self) -> frozenset[str]:
        """Every operation whose settled receipt may move the turn."""
        return frozenset({*self.start, self.approve.operation, self.request_changes.operation})


class Reminders(Record):
    """Wake the first active member of `pools[value]` (in the holder's group) for every
    `every_seconds` a record has waited on `value`, at most `max` times per turn."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pools: Annotated[dict[TurnValue, TurnValue], Field(min_length=1, max_length=MAX_VALUES)]
    every_seconds: Annotated[int, Field(strict=True, ge=300, le=86400)] = 3600
    max: Annotated[int, Field(strict=True, ge=1, le=48)] = 6


class Approval(Record):
    """A record that asks the owner to approve a versioned artifact (`label` v<N>).

    The version is `version_field` in the data, else the number `title_pattern` (one group)
    finds in the title; `url_field` may link it. Decision titles are
    `<Label> approved: <record_id> v<N>` and `<Label> changes requested: <record_id> v<N>`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9 _-]{0,31}$")]
    version_field: FieldName
    url_field: FieldName | None = None
    title_pattern: Annotated[str, Field(strict=True, min_length=1, max_length=200)] | None = None

    @field_validator("title_pattern")
    @classmethod
    def one_group(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                compiled = re.compile(value, re.IGNORECASE)
            except re.error as error:
                raise ValueError(f"title_pattern does not compile: {error}") from error
            if compiled.groups != 1:
                raise ValueError("title_pattern has exactly one group: the version number")
        return value


class OwnerSpec(Record):
    """The turn value that means the group's supervisor, and what the owner's decision does."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: TurnValue
    hand_to: TurnValue
    decisions_collection: (
        Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,63}$")] | None
    ) = None
    approval: Approval | None = None


class TurnSpec(Record):
    """Whose turn it is on the collection's records, and what moves it (ADR-046)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values: Annotated[tuple[TurnValue, ...], Field(min_length=1, max_length=MAX_VALUES)]
    live_states: Annotated[tuple[StateName, ...], Field(min_length=1, max_length=64)]
    board_states: Annotated[tuple[StateName, ...], Field(max_length=64)] = ()
    hold_argument: FieldName | None = "waiting_on"
    chain: ChainSpec | None = None
    reminders: Reminders | None = None
    owner: OwnerSpec | None = None

    @model_validator(mode="after")
    def values_known(self) -> Self:
        if len(set(self.values)) != len(self.values):
            raise ValueError("turn.values repeats a value")
        named: list[str] = []
        if self.chain is not None:
            named += [*self.chain.default_required, self.chain.on_changes, self.chain.on_complete]
            named += self.chain.approvers or ()
        if self.reminders is not None:
            named += list(self.reminders.pools)
        if self.owner is not None:
            named += [self.owner.value, self.owner.hand_to]
        unknown = sorted(set(named) - set(self.values))
        if unknown:
            raise ValueError(f"turn names values outside turn.values: {', '.join(unknown)}")
        if self.chain is not None:
            stray = sorted(set(self.chain.default_required) - set(self.approver_values()))
            if stray:
                raise ValueError(
                    f"chain.default_required names values that may not approve: {', '.join(stray)}"
                )
        return self

    def approver_values(self) -> tuple[str, ...]:
        """The values that may approve or be required: `chain.approvers`, else every value."""
        approvers = self.chain.approvers if self.chain is not None else None
        return self.values if approvers is None else approvers

    def check(
        self,
        states: Collection[str] | None,
        terminal: Collection[str],
        schema: Mapping[str, object],
    ) -> None:
        """Raise `TurnSpecError` unless the block fits its collection: it needs a state
        machine, its states exist and are not terminal, and a schema that forbids other
        properties (`additionalProperties: false`) lists every data field the block names."""
        if not states:
            raise TurnSpecError("turn needs a collection with states")
        listed = [*self.live_states, *self.board_states]
        if self.chain is not None and self.chain.restart is not None:
            listed.append(self.chain.restart.to)
        unknown = sorted(set(listed) - set(states))
        if unknown:
            raise TurnSpecError(f"turn names unknown states: {', '.join(unknown)}")
        final = sorted(set(self.live_states) & set(terminal))
        if final:
            raise TurnSpecError(f"turn.live_states may not be terminal: {', '.join(final)}")
        fields: list[str] = []
        if self.chain is not None:
            fields += [self.chain.required_field, self.chain.approved_field]
        if self.owner is not None and self.owner.approval is not None:
            approval = self.owner.approval
            fields.append(approval.version_field)
            if approval.url_field:
                fields.append(approval.url_field)
        if schema.get("additionalProperties", True) is not False:
            return
        properties = schema.get("properties")
        missing = sorted(
            f for f in set(fields) if not isinstance(properties, Mapping) or f not in properties
        )
        if missing:
            raise TurnSpecError(f"turn names fields outside the schema: {', '.join(missing)}")

    def moved_by(self, operation: str) -> bool:
        """Whether a settled receipt of `operation` naming a record may move its turn."""
        return self.chain is not None and operation in self.chain.operations()
