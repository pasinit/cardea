"""What the board tools (board 3) need beside the posts table.

`board_settings` holds one row per namespace that has switched the board on: no row, no board.
Posts gain a title, the post a reply answers, the mentions and the effect key that makes a
repeated call store once. The full-text index is kept by triggers, so a post is found by
search the moment it is stored.
"""

from alembic import op

revision = "m25_board_tools"
down_revision = "m24_board"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE board_settings (
      namespace TEXT PRIMARY KEY,
      channels_json TEXT NOT NULL,
      max_post_bytes INTEGER NOT NULL CHECK(max_post_bytes BETWEEN 1 AND 65536),
      max_posts_per_member_per_day INTEGER NOT NULL CHECK(max_posts_per_member_per_day >= 1),
      updated_at TEXT NOT NULL)""")
    op.execute("ALTER TABLE board_posts ADD COLUMN title TEXT")
    op.execute("ALTER TABLE board_posts ADD COLUMN parent_id INTEGER REFERENCES board_posts")
    op.execute("ALTER TABLE board_posts ADD COLUMN mentions_json TEXT")
    op.execute("ALTER TABLE board_posts ADD COLUMN effect_key TEXT")
    op.execute("ALTER TABLE board_posts ADD COLUMN receipt_id TEXT")
    op.execute(
        "CREATE UNIQUE INDEX board_posts_effect ON board_posts(namespace, effect_key) "
        "WHERE effect_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX board_posts_parent ON board_posts(parent_id) WHERE parent_id IS NOT NULL"
    )
    op.execute("CREATE VIRTUAL TABLE board_fts USING fts5(title, body)")
    op.execute("""CREATE TRIGGER board_posts_indexed AFTER INSERT ON board_posts
      BEGIN INSERT INTO board_fts(rowid, title, body)
        VALUES (new.post_id, coalesce(new.title, ''), new.body); END""")


def downgrade() -> None:
    raise RuntimeError("The board cannot be downgraded; restore a verified backup")
