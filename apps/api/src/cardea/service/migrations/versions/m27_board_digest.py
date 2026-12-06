"""Board digest (board 4): each member's read marker and the digest limits.

`board_markers` holds, per namespace and member, the last post the member's digest covered.
The digest limits live on the board's settings row.
"""

from alembic import op

revision = "m27_board_digest"
down_revision = "m26_board_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE board_settings ADD COLUMN digest_max_posts INTEGER NOT NULL DEFAULT 5 "
        "CHECK(digest_max_posts BETWEEN 1 AND 50)"
    )
    op.execute(
        "ALTER TABLE board_settings ADD COLUMN digest_max_bytes INTEGER NOT NULL DEFAULT 1500 "
        "CHECK(digest_max_bytes BETWEEN 200 AND 16384)"
    )
    op.execute("""CREATE TABLE board_markers (
      namespace TEXT NOT NULL,
      member_id TEXT NOT NULL,
      last_post_id INTEGER NOT NULL,
      updated_at TEXT NOT NULL,
      PRIMARY KEY (namespace, member_id))""")


def downgrade() -> None:
    raise RuntimeError("The board cannot be downgraded; restore a verified backup")
