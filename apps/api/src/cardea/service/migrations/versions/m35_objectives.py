"""Objectives with acceptance criteria and an independent verifier (ADR-045).

`objectives` holds one row per objective: who set it (`owner_id`), who answers for it (`lead`,
an agent or a pool), which pool decides it (`verifier`), its criteria and its state. A round is
one submission: `objective_rounds` keeps what the lead submitted, what the kernel observed, the
verdict and how the round closed. Rows are written only by the kernel, in the transaction of
the call that changed them, and a round's submission is never rewritten.
"""

from alembic import op

revision = "m35_objectives"
down_revision = "m34_artifact_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE objectives (
      objective_id TEXT PRIMARY KEY CHECK(objective_id GLOB 'obj-*'),
      namespace TEXT NOT NULL,
      parent_id TEXT REFERENCES objectives(objective_id),
      owner_id TEXT NOT NULL,
      lead TEXT NOT NULL,
      lead_kind TEXT NOT NULL CHECK(lead_kind IN ('instance','pool')),
      verifier TEXT NOT NULL,
      title TEXT NOT NULL CHECK(length(title) > 0),
      description TEXT NOT NULL,
      criteria_json TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('open','verifying','passed','failed','cancelled')),
      round INTEGER NOT NULL DEFAULT 0 CHECK(round >= 0),
      max_rounds INTEGER NOT NULL CHECK(max_rounds >= 1),
      deadline_seconds INTEGER NOT NULL CHECK(deadline_seconds >= 60),
      client_key TEXT,
      request_sha256 TEXT,
      receipt_id TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL)""")
    op.execute("CREATE INDEX objectives_by_namespace ON objectives(namespace, state)")
    op.execute("CREATE INDEX objectives_by_parent ON objectives(parent_id)")
    op.execute(
        "CREATE UNIQUE INDEX objectives_by_client_key ON objectives(namespace, owner_id, "
        "client_key) WHERE client_key IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX objectives_by_receipt ON objectives(receipt_id) "
        "WHERE receipt_id IS NOT NULL"
    )
    op.execute("""CREATE TABLE objective_rounds (
      objective_id TEXT NOT NULL REFERENCES objectives(objective_id),
      round INTEGER NOT NULL CHECK(round >= 1),
      submitter TEXT NOT NULL,
      summary TEXT NOT NULL,
      evidence_json TEXT NOT NULL,
      submitted_at TEXT NOT NULL,
      deadline TEXT NOT NULL,
      observed_json TEXT NOT NULL,
      verdict_json TEXT,
      verdict_by TEXT,
      state TEXT NOT NULL CHECK(state IN ('verifying','passed','failed')),
      source TEXT CHECK(source IN ('kernel','verifier')),
      failure TEXT,
      submit_receipt_id TEXT,
      verdict_receipt_id TEXT,
      closed_at TEXT,
      PRIMARY KEY (objective_id, round),
      CHECK((state = 'verifying') = (closed_at IS NULL)))""")
    op.execute(
        "CREATE INDEX objective_rounds_overdue ON objective_rounds(deadline) "
        "WHERE state = 'verifying'"
    )
    op.execute(
        "CREATE UNIQUE INDEX objective_rounds_by_submit ON objective_rounds(submit_receipt_id) "
        "WHERE submit_receipt_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX objective_rounds_by_verdict ON objective_rounds(verdict_receipt_id) "
        "WHERE verdict_receipt_id IS NOT NULL"
    )
    # What a `receipt` criterion reads (ADR-045 decision 3): the successful receipts of one
    # operation in one namespace, by settling time. The kernel's own table has no index on
    # the receipt's contents, and without this a criterion would read every receipt.
    op.execute(
        "CREATE INDEX operations_succeeded_by_name ON operations("
        "json_extract(snapshot,'$.request.name'),"
        "json_extract(snapshot,'$.request.resource.namespace'),"
        "json_extract(snapshot,'$.updated_at')) WHERE state='succeeded'"
    )
    # A round's submission, once made, is never rewritten; only its outcome is filled in.
    op.execute("""CREATE TRIGGER objective_rounds_submission_immutable
      BEFORE UPDATE OF objective_id, round, submitter, summary, evidence_json, submitted_at,
        deadline, observed_json, submit_receipt_id ON objective_rounds
      BEGIN SELECT RAISE(ABORT, 'objective_rounds submissions are immutable'); END""")


def downgrade() -> None:
    raise RuntimeError("Objectives cannot be downgraded; restore a verified backup")
