"""Rubric grader runs on work items: the kernel's own count of attempts and spend.

One row per grader run on a record. `attempt` and the spend before a run are derived from
these rows, never from what a grader reports. Rows are written only by the kernel and never
rewritten.
"""

from alembic import op

revision = "m37_rubric_grades"
down_revision = "m36_turn_spec"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE rubric_grades (
      namespace TEXT NOT NULL,
      collection TEXT NOT NULL,
      record_id TEXT NOT NULL,
      attempt INTEGER NOT NULL CHECK(attempt >= 1),
      outcome TEXT NOT NULL CHECK(outcome IN ('pass','revise','exhausted','budget')),
      score REAL NOT NULL,
      run_cost REAL NOT NULL CHECK(run_cost >= 0),
      spend REAL NOT NULL CHECK(spend >= 0),
      reasons_json TEXT NOT NULL,
      graded_at TEXT NOT NULL,
      PRIMARY KEY (namespace, collection, record_id, attempt))""")
