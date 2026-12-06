"""Mailbox owner kind (Needs you): a message to the owner is a question or an update.

`mailbox_messages.owner_kind` is `update` unless the sender says `question`. Only questions
count as waiting on the owner; updates go to a feed without a badge count.
"""

from alembic import op

revision = "m28_mail_owner_kind"
down_revision = "m27_board_digest"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE mailbox_messages ADD COLUMN owner_kind TEXT NOT NULL DEFAULT 'update' "
        "CHECK(owner_kind IN ('question','update'))"
    )


def downgrade() -> None:
    raise RuntimeError("The mailbox cannot be downgraded; restore a verified backup")
