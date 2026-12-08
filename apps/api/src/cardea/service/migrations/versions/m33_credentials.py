"""Model and egress call records (ADR-043).

`model_calls`: one row per request the model proxy answered or refused, with the tokens the
provider reported and the cost the configured price gives them. An attempt's cost is the sum of
its rows when the proxy served it. `egress_calls`: one row per request to a configured HTTP
upstream. Neither holds content or a key; `secret` is the bound secret's name. An attempt's
refusals past a cap are counted in one row (`outcome` `refusals_suppressed`, `calls` the
count) so a looping session cannot grow the journal without bound.
"""

from alembic import op

revision = "m33_credentials"
down_revision = "m32_run_commands"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE model_calls (
      call_id INTEGER PRIMARY KEY AUTOINCREMENT,
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      namespace TEXT NOT NULL,
      endpoint TEXT NOT NULL CHECK(endpoint IN ('messages','count_tokens')),
      model TEXT NOT NULL,
      secret TEXT NOT NULL,
      input_tokens INTEGER NOT NULL CHECK(input_tokens >= 0),
      output_tokens INTEGER NOT NULL CHECK(output_tokens >= 0),
      cache_read_tokens INTEGER NOT NULL CHECK(cache_read_tokens >= 0),
      cache_write_tokens INTEGER NOT NULL CHECK(cache_write_tokens >= 0),
      cost_usd REAL CHECK(cost_usd IS NULL OR cost_usd >= 0),
      status INTEGER NOT NULL,
      outcome TEXT NOT NULL,
      duration_ms INTEGER NOT NULL CHECK(duration_ms >= 0),
      calls INTEGER NOT NULL DEFAULT 1 CHECK(calls >= 1),
      at TEXT NOT NULL)""")
    op.execute("CREATE INDEX model_calls_by_task ON model_calls(task_id, attempt)")
    op.execute("""CREATE TABLE egress_calls (
      call_id INTEGER PRIMARY KEY AUTOINCREMENT,
      task_id TEXT NOT NULL REFERENCES tasks(task_id),
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      namespace TEXT NOT NULL,
      upstream TEXT NOT NULL,
      method TEXT NOT NULL,
      path TEXT NOT NULL,
      status INTEGER NOT NULL,
      outcome TEXT NOT NULL,
      bytes_sent INTEGER NOT NULL CHECK(bytes_sent >= 0),
      bytes_received INTEGER NOT NULL CHECK(bytes_received >= 0),
      duration_ms INTEGER NOT NULL CHECK(duration_ms >= 0),
      calls INTEGER NOT NULL DEFAULT 1 CHECK(calls >= 1),
      at TEXT NOT NULL)""")
    op.execute("CREATE INDEX egress_calls_by_task ON egress_calls(task_id, attempt)")


def downgrade() -> None:
    raise RuntimeError("Credential call records cannot be downgraded; restore a verified backup")
