"""The optional team message board's storage (board 2).

The tables exist whether or not the host file enables the board: the switch decides what the
kernel registers, never whether the schema exists. A board that is switched off keeps its
posts untouched; switching it on again restores them.
"""

from alembic import op

revision = "m24_board"
down_revision = "m23_mailbox_notice_seen_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE board_posts (
      post_id INTEGER PRIMARY KEY AUTOINCREMENT,
      namespace TEXT NOT NULL,
      channel TEXT NOT NULL CHECK(channel GLOB '[a-z]*' AND length(channel) <= 32),
      author_id TEXT NOT NULL,
      body TEXT NOT NULL CHECK(length(body) > 0 AND length(CAST(body AS BLOB)) <= 65536),
      created_at TEXT NOT NULL,
      pinned_by TEXT,
      pinned_at TEXT,
      CHECK((pinned_by IS NULL) = (pinned_at IS NULL)))""")
    op.execute("CREATE INDEX board_posts_channel ON board_posts(namespace, channel, post_id)")
    op.execute("CREATE INDEX board_posts_author ON board_posts(namespace, author_id, created_at)")
    op.execute(
        "CREATE INDEX board_posts_pinned ON board_posts(namespace, post_id) "
        "WHERE pinned_by IS NOT NULL"
    )
    # A post's text, author, channel and time never change; only its pin does.
    op.execute("""CREATE TRIGGER board_posts_immutable
      BEFORE UPDATE OF namespace, channel, author_id, body, created_at ON board_posts
      BEGIN SELECT RAISE(ABORT, 'board_posts text is immutable'); END""")


def downgrade() -> None:
    raise RuntimeError("The board cannot be downgraded; restore a verified backup")
