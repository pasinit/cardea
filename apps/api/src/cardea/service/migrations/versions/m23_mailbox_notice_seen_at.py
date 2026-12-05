"""When a notice was first shown to a run, to measure notice latency (push 3/3)."""

from alembic import op

revision = "m23_mailbox_notice_seen_at"
down_revision = "m22_mailbox_notice_states"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE mailbox_notice_states ADD COLUMN seen_at TEXT")
    op.execute("UPDATE mailbox_notice_states SET seen_at=updated_at WHERE state!='notified'")


def downgrade() -> None:
    raise RuntimeError("Mailbox notice states cannot be downgraded; restore a verified backup")
