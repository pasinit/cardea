"""Mailbox notices: a short, bodiless pointer to each delivery (push notifications 1/2).

The mailbox stays the source of truth. A notice is written with its delivery when the
notices flag is on; it carries no message body, only a bounded preview. Injections record
which run was shown which notice, so a notice is shown to a run at most once.
"""

from alembic import op

revision = "m21_mailbox_notices"
down_revision = "m20_run_traceparent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE mailbox_notices (
      notice_id INTEGER PRIMARY KEY AUTOINCREMENT,
      delivery_id INTEGER NOT NULL UNIQUE REFERENCES mailbox_deliveries(delivery_id),
      message_id TEXT NOT NULL REFERENCES mailbox_messages(message_id),
      namespace TEXT NOT NULL,
      recipient_id TEXT REFERENCES principals(principal_id),
      pool TEXT,
      sender_id TEXT NOT NULL,
      kind TEXT NOT NULL CHECK(kind IN ('message','notice')),
      priority TEXT NOT NULL CHECK(priority IN ('normal','high')),
      preview TEXT NOT NULL CHECK(length(preview) <= 200),
      sent_at TEXT NOT NULL,
      CHECK(recipient_id IS NOT NULL OR pool IS NOT NULL))""")
    op.execute(
        "CREATE INDEX mailbox_notices_inbox ON mailbox_notices(namespace, recipient_id, notice_id)"
    )
    op.execute(
        "CREATE INDEX mailbox_notices_pool ON mailbox_notices(namespace, pool, notice_id) "
        "WHERE pool IS NOT NULL"
    )
    op.execute("""CREATE TABLE mailbox_notice_injections (
      notice_id INTEGER NOT NULL REFERENCES mailbox_notices(notice_id),
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      at TEXT NOT NULL,
      PRIMARY KEY (notice_id, task_id))""")
    for table in ("mailbox_notices", "mailbox_notice_injections"):
        for action in ("UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER {table}_no_{action.lower()}
              BEFORE {action} ON {table}
              BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END""")


def downgrade() -> None:
    raise RuntimeError("Mailbox notices cannot be downgraded; restore a verified backup")
