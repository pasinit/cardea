"""Receipt trace export cursor (ADR-041).

One row: the cursor of the last `kernel.operations` event whose receipt was exported (or
skipped). The exporter reads events after it, sends their spans and only then moves it, so
a failed or interrupted export is sent again on the next tick (at least once).
"""

from alembic import op

revision = "m31_receipt_export"
down_revision = "m30_mailbox_dead_actions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE receipt_export_cursor (
      id INTEGER PRIMARY KEY CHECK(id = 1),
      cursor INTEGER NOT NULL CHECK(cursor >= 0),
      updated_at TEXT NOT NULL)""")


def downgrade() -> None:
    raise RuntimeError("Receipt export state cannot be downgraded; restore a verified backup")
