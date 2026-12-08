"""Command records of workspace sessions and their export cursor (ADR-042).

`run_commands` holds one row per tool call of a workspace session, stored under the
attempt's lease. `seq` counts a task's records across its attempts, in the order the kernel
stored them; `id` is the table-wide order the exporter's cursor follows. A call the session
reports twice is stored once (`call_id`). `run_command_drops` counts the records an attempt
sent past its bound, which are not stored. `command_export_cursor` is the id of the last
record exported (or skipped), moved only after a successful export.
"""

from alembic import op

revision = "m32_run_commands"
down_revision = "m31_receipt_export"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE run_commands (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      seq INTEGER NOT NULL CHECK(seq >= 1),
      received_at TEXT NOT NULL,
      call_id TEXT NOT NULL,
      tool TEXT NOT NULL,
      input TEXT NOT NULL,
      input_truncated INTEGER NOT NULL CHECK(input_truncated IN (0,1)),
      failed INTEGER NOT NULL CHECK(failed IN (0,1)),
      exit_code INTEGER,
      duration_ms INTEGER NOT NULL CHECK(duration_ms >= 0),
      output_bytes INTEGER NOT NULL CHECK(output_bytes >= 0),
      output_sha256 TEXT NOT NULL,
      mcp INTEGER NOT NULL CHECK(mcp IN (0,1)),
      flags TEXT NOT NULL,
      UNIQUE(task_id, seq))""")
    op.execute("CREATE INDEX run_commands_by_attempt ON run_commands(task_id, attempt)")
    op.execute(
        "CREATE UNIQUE INDEX run_commands_by_call ON run_commands(task_id, attempt, call_id) "
        "WHERE call_id <> ''"
    )
    op.execute("""CREATE TABLE run_command_drops (
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      dropped INTEGER NOT NULL CHECK(dropped >= 1),
      PRIMARY KEY(task_id, attempt))""")
    op.execute("""CREATE TABLE command_export_cursor (
      id INTEGER PRIMARY KEY CHECK(id = 1),
      cursor INTEGER NOT NULL CHECK(cursor >= 0),
      updated_at TEXT NOT NULL)""")


def downgrade() -> None:
    raise RuntimeError("Command records cannot be downgraded; restore a verified backup")
