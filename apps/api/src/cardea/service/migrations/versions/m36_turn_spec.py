"""A collection's turn block (ADR-046): the `work` collections of earlier releases get it.

Before this revision the kernel itself knew whose turn it is on a work item: the roles, the
`vcs.*` operations that move the turn, the hourly reminders and the owner's mock approvals. The
same process is now a `turn` block in the collection's spec. A stored collection named `work`
whose states include `in_progress` and `in_review`, and which has no `turn`, gets that block,
so an upgraded store behaves as before without a re-apply. The block is fitted to the
collection (`block`): states it lacks or finishes in are left out of `live_states`, and a
collection that cannot hold it is left unchanged.

The block is stored as `CollectionSpec.spec_json` writes it (defaults included) and the digest
is recomputed from the stored spec as the apply path does (SHA-256 of its RFC 8785 form), so
applying the team kit's collection again is "unchanged". The generation is not touched: the
spec means what it meant. This is the only place the old names remain.
"""

import json
from hashlib import sha256
from typing import Any

import rfc8785
from alembic import op

revision = "m36_turn_spec"
down_revision = "m35_objectives"
branch_labels = None
depends_on = None

# The data fields the block writes beyond `waiting_on` and `waiting_since`.
FIELDS = ("required_reviewers", "reviewed_by", "mock_version", "mock_url")
TURN: dict[str, Any] = {
    "values": ["dev", "ux", "pe", "tl", "owner", "merger"],
    "live_states": ["in_progress", "in_review", "approved"],
    "board_states": ["in_progress", "in_review"],
    "hold_argument": "waiting_on",
    "chain": {
        "required_field": "required_reviewers",
        "default_required": ["tl"],
        "approvers": ["ux", "pe", "tl"],
        "approved_field": "reviewed_by",
        "approver": "pool_suffix",
        "start": ["vcs.open_change", "vcs.push_branch"],
        "approve": {"operation": "vcs.review", "match": {"/event": "APPROVE"}},
        "request_changes": {"operation": "vcs.review", "match": {"/event": "REQUEST_CHANGES"}},
        "on_changes": "dev",
        "on_complete": "merger",
        "restart": {"to": "in_review", "cites": ["vcs.hand_over"]},
    },
    "reminders": {
        "pools": {"tl": "tl", "pe": "pe", "ux": "ux"},
        "every_seconds": 3600,
        "max": 6,
    },
    "owner": {
        "value": "owner",
        "hand_to": "tl",
        "decisions_collection": "decisions",
        "approval": {
            "label": "mock",
            "version_field": "mock_version",
            "url_field": "mock_url",
            "title_pattern": "\\bmock v(\\d+)\\b",
        },
    },
}


def block(spec: dict[str, Any]) -> dict[str, Any] | None:
    """The turn block for one stored collection spec, or None to leave it alone.

    Fitted to the collection as the kernel's checks would at apply: the live and board states
    are those of the block that the collection has and does not finish in (the old code never
    moved a record elsewhere), and a collection that cannot hold the block (a board state
    missing or terminal, a closed schema that lacks the fields it writes) keeps no block,
    because a stored block that does not fit its collection is refused when the spec loads."""
    states, terminal = spec.get("states") or [], spec.get("terminal") or []
    if spec.get("turn") or any(s not in states or s in terminal for s in TURN["board_states"]):
        return None
    schema = spec.get("schema") or {}
    if schema.get("additionalProperties", True) is False:
        properties = schema.get("properties")
        if not isinstance(properties, dict) or any(f not in properties for f in FIELDS):
            return None
    live = [s for s in TURN["live_states"] if s in states and s not in terminal]
    return {**TURN, "live_states": live}


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.exec_driver_sql(
        "SELECT namespace,spec_json FROM collections WHERE name='work' AND deleted_at IS NULL"
    ).all()
    for namespace, text in rows:
        spec = json.loads(text)
        turn = block(spec)
        if turn is None:
            continue
        spec["turn"] = turn
        connection.exec_driver_sql(
            "UPDATE collections SET spec_json=?,spec_digest=? WHERE namespace=? AND name='work'",
            (json.dumps(spec), sha256(rfc8785.dumps(spec)).hexdigest(), namespace),
        )


def downgrade() -> None:
    raise RuntimeError("Turn blocks cannot be downgraded; restore a verified backup")
