"""A collection's turn block (ADR-046): the `work` collections of earlier releases get it.

Before this revision the kernel itself knew whose turn it is on a work item: the roles, the
`vcs.*` operations that move the turn, the hourly reminders and the owner's mock approvals. The
same process is now a `turn` block in the collection's spec. A stored collection named `work`
whose states include `in_progress` and `in_review`, and which has no `turn`, gets exactly that
block, so an upgraded store behaves as before without a re-apply.

The block is stored as `CollectionSpec.spec_json` writes it (defaults included) and the digest
is recomputed from the stored spec as the apply path does (SHA-256 of its RFC 8785 form), so
applying the team kit's collection again is "unchanged". The generation is not touched: the
spec means what it meant. This is the only place the old names remain.
"""

import json
from hashlib import sha256

import rfc8785
from alembic import op

revision = "m36_turn_spec"
down_revision = "m35_objectives"
branch_labels = None
depends_on = None

TURN = {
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


def upgrade() -> None:
    connection = op.get_bind()
    rows = connection.exec_driver_sql(
        "SELECT namespace,spec_json FROM collections WHERE name='work'"
    ).all()
    for namespace, text in rows:
        spec = json.loads(text)
        states = spec.get("states") or []
        if "in_progress" not in states or "in_review" not in states or spec.get("turn"):
            continue
        spec["turn"] = TURN
        connection.exec_driver_sql(
            "UPDATE collections SET spec_json=?,spec_digest=? WHERE namespace=? AND name='work'",
            (json.dumps(spec), sha256(rfc8785.dumps(spec)).hexdigest(), namespace),
        )


def downgrade() -> None:
    raise RuntimeError("Turn blocks cannot be downgraded; restore a verified backup")
