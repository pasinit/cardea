"""Notice states, per-recipient sequence numbers, deferral and retry backoff (push 2/2).

A notice is `notified`, then `seen` (shown to a run), `read` (its delivery leased) and
`done` (consumed). Each notice has a sequence number in its owner's stream (an instance, or
`pool:<name>`), so a client that reports the last number it saw is replayed the gap.
`defer_until` snoozes a notice; `retry_after` backs off the redelivery of a failed delivery.
"""

from alembic import op

revision = "m22_mailbox_notice_states"
down_revision = "m21_mailbox_notices"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE mailbox_deliveries ADD COLUMN retry_after TEXT")
    op.execute("""CREATE TABLE mailbox_notice_states (
      notice_id INTEGER PRIMARY KEY REFERENCES mailbox_notices(notice_id),
      owner TEXT NOT NULL,
      seq INTEGER NOT NULL CHECK(seq >= 1),
      state TEXT NOT NULL CHECK(state IN ('notified','seen','read','done')),
      defer_until TEXT,
      updated_at TEXT NOT NULL,
      UNIQUE(owner, seq))""")
    # A notice shown again to a run after its deferral ended: once per run and deadline.
    op.execute("""CREATE TABLE mailbox_notice_reinjections (
      notice_id INTEGER NOT NULL REFERENCES mailbox_notices(notice_id),
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      defer_until TEXT NOT NULL,
      PRIMARY KEY (notice_id, task_id, defer_until))""")
    op.execute(
        "INSERT INTO mailbox_notice_states(notice_id,owner,seq,state,updated_at) "
        "SELECT notice_id, owner, ROW_NUMBER() OVER (PARTITION BY owner ORDER BY notice_id), "
        "'notified', sent_at FROM (SELECT notice_id, sent_at, "
        "COALESCE(recipient_id, 'pool:' || pool) AS owner FROM mailbox_notices)"
    )


def downgrade() -> None:
    raise RuntimeError("Mailbox notice states cannot be downgraded; restore a verified backup")
