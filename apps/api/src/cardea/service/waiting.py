"""Whose turn it is on a work item, and since when (`waiting_on`, `waiting_since`).

Two fields in the record's data, written by the kernel in the transaction of the event that
moves the turn, so they cannot drift from it:

* `vcs.open_change` / `vcs.push_branch` naming the record: the reviewers still required;
* `vcs.review` REQUEST_CHANGES: the developer; APPROVE: the next required reviewer who has
  not approved, or the merger once all have;
* a `records.transition` carrying `args.waiting_on`: a hold (whoever set it) or a question
  to the owner;
* a transition into review citing `vcs.hand_over` (a repoint): the first required reviewer;
* a terminal state clears both.

The required reviewers are the item's `required_reviewers` (a list of `ux`, `pe`, `tl`);
without it the team lead is the reviewer. `waiting_since` changes only when `waiting_on`
does. Items without the fields are "not recorded".
"""

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa

from cardea.service.database import Fault

WAITING_ON = ("dev", "ux", "pe", "tl", "owner", "merger")
REVIEWERS = ("ux", "pe", "tl")
FIELDS = ("waiting_on", "waiting_since")
PASSED = "reviewed_by"


def validate(value: object) -> str:
    """The enum value, or a refusal naming the allowed ones."""
    if not isinstance(value, str) or value not in WAITING_ON:
        raise Fault("waiting_on_invalid", f"waiting_on must be one of {', '.join(WAITING_ON)}", 400)
    return value


def required(data: Mapping[str, Any]) -> list[str]:
    found = data.get("required_reviewers")
    chosen = [r for r in REVIEWERS if isinstance(found, list) and r in found]
    return chosen or ["tl"]


def role_of(pool: str | None) -> str | None:
    """`dev-team.ux` -> `ux`: the role a reviewing member holds."""
    role = pool.rsplit(".", 1)[-1] if pool else None
    return role if role in REVIEWERS else None


def turn(
    data: Mapping[str, Any], operation: str, arguments: Mapping[str, Any], role: str | None
) -> tuple[str, list[str]] | None:
    """The new (`waiting_on`, `reviewed_by`) after an event, or None when it moves nothing."""
    reviewed = [r for r in data.get(PASSED, []) if r in REVIEWERS]
    need = required(data)
    if operation in ("vcs.open_change", "vcs.push_branch"):
        return need[0], []
    if operation != "vcs.review":
        return None
    event = arguments.get("event")
    if event == "REQUEST_CHANGES":
        return "dev", [r for r in reviewed if r != role]
    if event == "APPROVE":
        if role in need and role not in reviewed:
            reviewed = [*reviewed, role]
        left = [r for r in need if r not in reviewed]
        return (left[0] if left else "merger"), reviewed
    return None


def apply(
    data: Mapping[str, Any], waiting_on: str | None, at: datetime, reviewed: list[str] | None = None
) -> dict[str, Any]:
    """`data` with the new turn; `waiting_since` resets only when `waiting_on` changes.
    `waiting_on` None clears both fields."""
    new = {k: v for k, v in data.items() if k not in FIELDS}
    if waiting_on is None:
        new.pop(PASSED, None)
        return new
    new["waiting_on"] = validate(waiting_on)
    same = data.get("waiting_on") == waiting_on and isinstance(data.get("waiting_since"), str)
    new["waiting_since"] = data["waiting_since"] if same else at.isoformat()
    if reviewed is not None:
        new[PASSED] = reviewed
    return new


def record_event(
    conn: sa.Connection,
    namespace: str,
    operation: str,
    arguments: Mapping[str, Any],
    role: str | None,
    at: datetime,
) -> None:
    """Move the turn of the open item an operation names by `record_id`, if any."""
    record_id = arguments.get("record_id")
    if not isinstance(record_id, str):
        return
    row = conn.exec_driver_sql(
        "SELECT seq,state,data_json FROM records WHERE namespace=? AND record_id=? "
        "AND collection='work'",
        (namespace, record_id),
    ).first()
    if row is None or row[1] not in ("in_progress", "in_review", "approved"):
        return
    data = json.loads(row[2])
    moved = turn(data, operation, arguments, role)
    if moved is None:
        return
    new = apply(data, moved[0], at, moved[1])
    if new != data:
        conn.exec_driver_sql(
            "UPDATE records SET data_json=? WHERE seq=?", (json.dumps(new), row[0])
        )


def repointed(
    data: Mapping[str, Any], operation: str | None, to: str, at: datetime
) -> dict[str, Any]:
    """`data` after a transition into review that cites `vcs.hand_over` (a repoint): another
    pull request is the change now, so its review starts over with the first reviewer."""
    if operation != "vcs.hand_over" or to != "in_review":
        return dict(data)
    return apply(data, required(data)[0], at, [])


def hold(data: Mapping[str, Any], arguments: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    """`data` after a transition naming `args.waiting_on` (validated); unchanged without it."""
    args = arguments.get("args")
    if not isinstance(args, dict) or "waiting_on" not in args:
        return dict(data)
    return apply(data, validate(args["waiting_on"]), at)


BOARD_STATES = ("in_progress", "in_review")


def shown(state: object, on: object, since: object) -> dict[str, Any]:
    """The turn as the work board shows it: only for items being worked, bad values as None."""
    if state not in BOARD_STATES:
        return {}
    return {
        "waiting_on": on if on in WAITING_ON else None,
        "waiting_since": since if isinstance(since, str) else None,
    }
