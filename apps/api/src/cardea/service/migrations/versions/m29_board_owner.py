"""The owner's board page (board 5): the owner's own read marker.

`board_owner_marker` holds, per namespace, the last post the owner marked as read. It is
separate from the members' `board_markers`.
"""

from alembic import op

revision = "m29_board_owner"
down_revision = "m28_mail_owner_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE board_owner_marker (
      namespace TEXT PRIMARY KEY,
      last_post_id INTEGER NOT NULL,
      updated_at TEXT NOT NULL)""")


def downgrade() -> None:
    raise RuntimeError("The board cannot be downgraded; restore a verified backup")
