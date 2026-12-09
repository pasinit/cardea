"""The team kit's `turn` block (ADR-046 decision 3), and how a test gives it to a collection.

Tests that plant records in a collection without applying the team kit use this block, so they
run with the configuration the deployed teams have. `set_turn` writes the block into the stored
collection spec, as applying it would.
"""

import json
from typing import Any

import sqlalchemy as sa

TEAM_KIT_TURN: dict[str, Any] = {
    "values": ["dev", "ux", "pe", "tl", "owner", "merger"],
    "live_states": ["in_progress", "in_review", "approved"],
    "board_states": ["in_progress", "in_review"],
    "chain": {
        "required_field": "required_reviewers",
        "default_required": ["tl"],
        "approved_field": "reviewed_by",
        "start": ["vcs.open_change", "vcs.push_branch"],
        "approve": {"operation": "vcs.review", "match": {"/event": "APPROVE"}},
        "request_changes": {"operation": "vcs.review", "match": {"/event": "REQUEST_CHANGES"}},
        "on_changes": "dev",
        "on_complete": "merger",
        "restart": {"to": "in_review", "cites": ["vcs.hand_over"]},
    },
    "reminders": {"pools": {"tl": "tl", "pe": "pe", "ux": "ux"}, "every_seconds": 3600, "max": 6},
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


def set_turn(
    conn: sa.Connection, namespace: str, collection: str, turn: dict[str, Any] | None
) -> None:
    """Put `turn` in the stored spec of an existing collection (none removes the block)."""
    spec = json.loads(
        conn.exec_driver_sql(
            "SELECT spec_json FROM collections WHERE namespace=? AND name=?",
            (namespace, collection),
        ).scalar_one()
    )
    if turn is None:
        spec.pop("turn", None)
    else:
        spec["turn"] = turn
    conn.exec_driver_sql(
        "UPDATE collections SET spec_json=? WHERE namespace=? AND name=?",
        (json.dumps(spec), namespace, collection),
    )
