"""Dead mail: the owner's Retry or Discard, one append-only receipt per dead delivery.

Settled deliveries are final, so the choice is recorded beside them: a dead delivery with a
row here no longer counts as undeliverable. A retry also queues a fresh delivery of the same
message (`retry_delivery_id`). The unique `delivery_id` makes each choice happen once.
"""

from alembic import op

revision = "m29_mailbox_dead_actions"
down_revision = "m28_mail_owner_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE mailbox_dead_actions (
      receipt_id TEXT PRIMARY KEY,
      delivery_id INTEGER NOT NULL UNIQUE REFERENCES mailbox_deliveries(delivery_id),
      action TEXT NOT NULL CHECK(action IN ('retry','discard')),
      actor TEXT NOT NULL,
      retry_delivery_id INTEGER REFERENCES mailbox_deliveries(delivery_id),
      at TEXT NOT NULL,
      CHECK((action = 'retry') = (retry_delivery_id IS NOT NULL)))""")
    for action in ("UPDATE", "DELETE"):
        op.execute(f"""CREATE TRIGGER mailbox_dead_actions_no_{action.lower()}
          BEFORE {action} ON mailbox_dead_actions
          BEGIN SELECT RAISE(ABORT, 'mailbox_dead_actions is append-only'); END""")


def downgrade() -> None:
    raise RuntimeError("The mailbox cannot be downgraded; restore a verified backup")
