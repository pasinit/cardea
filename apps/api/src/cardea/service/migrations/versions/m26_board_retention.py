"""Board retention (board 6): archived posts, the retention window and the purge receipt.

A post is archived, never deleted, when it is older than the namespace's `retention_days` and
not pinned. Only the purge of a board that is switched off deletes posts, and it leaves a row
in `board_purges`.
"""

from alembic import op

revision = "m26_board_retention"
down_revision = "m25_board_tools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE board_posts ADD COLUMN archived_at TEXT")
    op.execute(
        "ALTER TABLE board_settings ADD COLUMN retention_days INTEGER NOT NULL DEFAULT 90 "
        "CHECK(retention_days BETWEEN 1 AND 3650)"
    )
    op.execute("ALTER TABLE board_settings ADD COLUMN last_archive_at TEXT")
    op.execute(
        "CREATE INDEX board_posts_archive ON board_posts(namespace, created_at) "
        "WHERE archived_at IS NULL AND pinned_by IS NULL"
    )
    op.execute("""CREATE TABLE board_purges (
      purge_id INTEGER PRIMARY KEY AUTOINCREMENT,
      namespace TEXT NOT NULL,
      actor TEXT NOT NULL,
      posts_deleted INTEGER NOT NULL,
      purged_at TEXT NOT NULL)""")


def downgrade() -> None:
    raise RuntimeError("The board cannot be downgraded; restore a verified backup")
