"""Whose turn it is on a record, and since when (`waiting_on`, `waiting_since`), ADR-046.

Two fields in the record's data, written by the kernel in the transaction of the event that
moves the turn, so they cannot drift from it. Every name comes from the collection's
`TurnSpec`; this module holds no role, collection or operation of its own:

* an operation in `chain.start` naming the record: the approvers still required;
* the `chain.request_changes` event: `chain.on_changes`, and the requester's approval goes;
* the `chain.approve` event: the next required approver who has not approved, or
  `chain.on_complete` once all have;
* a `records.transition` carrying the `hold_argument`: a hold (whoever set it) or a question;
* a transition into `chain.restart.to` citing one of `chain.restart.cites` (a repoint): the
  first required approver, with the approvals cleared;
* a terminal state clears both fields and the approvals.

The required approvers are the item's `chain.required_field` list, kept in the order of
`turn.values` (the configuration decides who is asked first, the item only who is needed);
without it, `chain.default_required`. `waiting_since` changes only when `waiting_on` does.
Items without the fields are "not recorded".
"""

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa

from cardea.service.database import Fault
from cardea.service.models import matches
from cardea.service.turn_spec import EventMatch, TurnSpec

FIELDS = ("waiting_on", "waiting_since")


def validate(spec: TurnSpec, value: object) -> str:
    """The turn value, or a refusal naming the allowed ones."""
    if not isinstance(value, str) or value not in spec.values:
        raise Fault(
            "waiting_on_invalid", f"waiting_on must be one of {', '.join(spec.values)}", 400
        )
    return value


def required(spec: TurnSpec, data: Mapping[str, Any]) -> list[str]:
    """The approvers the item needs, in the order of `turn.values` (only values that may
    approve); the chain's default without a list, or with one that names none."""
    chain = spec.chain
    if chain is None:
        return []
    found = data.get(chain.required_field)
    chosen = [v for v in spec.approver_values() if isinstance(found, list) and v in found]
    return chosen or list(chain.default_required)


def approver_of(spec: TurnSpec, pool: str | None) -> str | None:
    """`dev-team.ux` -> `ux`: the approver a member holds, when that value may approve."""
    value = pool.rsplit(".", 1)[-1] if pool else None
    return value if value in spec.approver_values() else None


def _event(event: EventMatch, operation: str, arguments: Mapping[str, Any]) -> bool:
    return operation == event.operation and matches(event.match, dict(arguments))


def turn(
    spec: TurnSpec,
    data: Mapping[str, Any],
    operation: str,
    arguments: Mapping[str, Any],
    approver: str | None,
) -> tuple[str, list[str]] | None:
    """The new (`waiting_on`, approvals) after an event, or None when it moves nothing."""
    chain = spec.chain
    if chain is None:
        return None
    found = data.get(chain.approved_field)
    allowed = spec.approver_values()
    approved = [v for v in found if v in allowed] if isinstance(found, list) else []
    need = required(spec, data)
    if operation in chain.start:
        return need[0], []
    if _event(chain.request_changes, operation, arguments):
        return chain.on_changes, [v for v in approved if v != approver]
    if _event(chain.approve, operation, arguments):
        if approver in need and approver not in approved:
            approved = [*approved, approver]
        left = [v for v in need if v not in approved]
        return (left[0] if left else chain.on_complete), approved
    return None


def apply(
    spec: TurnSpec,
    data: Mapping[str, Any],
    waiting_on: str | None,
    at: datetime,
    approved: list[str] | None = None,
) -> dict[str, Any]:
    """`data` with the new turn; `waiting_since` resets only when `waiting_on` changes.
    `waiting_on` None clears both fields and the approvals."""
    new = {k: v for k, v in data.items() if k not in FIELDS}
    chain = spec.chain
    if waiting_on is None:
        if chain is not None:
            new.pop(chain.approved_field, None)
        return new
    new["waiting_on"] = validate(spec, waiting_on)
    same = data.get("waiting_on") == waiting_on and isinstance(data.get("waiting_since"), str)
    new["waiting_since"] = data["waiting_since"] if same else at.isoformat()
    if approved is not None and chain is not None:
        new[chain.approved_field] = approved
    return new


def record_event(
    conn: sa.Connection,
    namespace: str,
    turns: Mapping[str, TurnSpec],
    operation: str,
    arguments: Mapping[str, Any],
    pool: str | None,
    at: datetime,
) -> None:
    """Move the turn of the live record an operation names by `record_id`, if its collection
    is one of `turns` (collection name -> turn block) and its chain lists the operation.
    `pool` is the caller's pool (`<group>.<pool>`), which names the approver."""
    record_id = arguments.get("record_id")
    moving = {name: spec for name, spec in turns.items() if spec.moved_by(operation)}
    if not isinstance(record_id, str) or not moving:
        return
    row = conn.exec_driver_sql(
        "SELECT seq,collection,state,data_json FROM records WHERE namespace=? AND record_id=? "
        f"AND collection IN ({','.join('?' * len(moving))})",
        (namespace, record_id, *moving),
    ).first()
    if row is None:
        return
    spec = moving[row[1]]
    if row[2] not in spec.live_states:
        return
    data = json.loads(row[3])
    moved = turn(spec, data, operation, arguments, approver_of(spec, pool))
    if moved is None:
        return
    new = apply(spec, data, moved[0], at, moved[1])
    if new != data:
        conn.exec_driver_sql(
            "UPDATE records SET data_json=? WHERE seq=?", (json.dumps(new), row[0])
        )


def repointed(
    spec: TurnSpec, data: Mapping[str, Any], operation: str | None, to: str, at: datetime
) -> dict[str, Any]:
    """`data` after a transition into `chain.restart.to` that cites one of its operations (a
    repoint): another change is the subject now, so its review starts over with the first
    required approver."""
    chain = spec.chain
    restart = chain.restart if chain is not None else None
    if restart is None or operation not in restart.cites or to != restart.to:
        return dict(data)
    return apply(spec, data, required(spec, data)[0], at, [])


def hold(
    spec: TurnSpec, data: Mapping[str, Any], arguments: Mapping[str, Any], at: datetime
) -> dict[str, Any]:
    """`data` after a transition naming `args.<hold_argument>` (validated); unchanged without
    it, or when the block has no hold argument."""
    args = arguments.get("args")
    key = spec.hold_argument
    if key is None or not isinstance(args, dict) or key not in args:
        return dict(data)
    return apply(spec, data, validate(spec, args[key]), at)


def shown(spec: TurnSpec | None, state: object, on: object, since: object) -> dict[str, Any]:
    """The turn as a board shows it: only for records in `board_states` of a collection with a
    turn block, bad values as None."""
    if spec is None or state not in spec.board_states:
        return {}
    return {
        "waiting_on": on if on in spec.values else None,
        "waiting_since": since if isinstance(since, str) else None,
    }
