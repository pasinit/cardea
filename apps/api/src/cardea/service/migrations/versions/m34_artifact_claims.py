"""Claims on artifacts (ADR-044).

One row per acquisition. A repository's claims (`path`, `branch`, `change`) are host-wide:
the alias comes from the host's one repository registry and is shared by every namespace, so
a key has at most one live row across them. A `name` belongs to its namespace. `namespace` is
the holder's, whatever the kind, and bounds who may force-release. Released rows stay as
history, and the epoch of a key continues across them, so a fencing token never repeats.
`receipt_id` and `release_receipt_id` name the calls that took and gave back the claim, so an
interrupted call reconciles from the store.
"""

from alembic import op

revision = "m34_artifact_claims"
down_revision = "m33_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE artifact_claims (
      claim_id TEXT PRIMARY KEY,
      namespace TEXT NOT NULL,
      repository TEXT NOT NULL,
      kind TEXT NOT NULL CHECK(kind IN ('path','branch','change','name')),
      "key" TEXT NOT NULL,
      holder TEXT NOT NULL,
      epoch INTEGER NOT NULL CHECK(epoch >= 1),
      lease_expires_at TEXT NOT NULL,
      created_at TEXT NOT NULL,
      released_at TEXT,
      release_reason TEXT,
      note TEXT,
      receipt_id TEXT,
      release_receipt_id TEXT,
      CHECK((kind = 'name') = (repository = '')))""")
    # The key's scope: a repository's claims are host-wide, a name's are its namespace's.
    for scope, where in (
        ("repo", 'repository, kind, "key"'),
        ("name", 'namespace, "key"'),
    ):
        applies = "repository != ''" if scope == "repo" else "repository = ''"
        op.execute(
            f"CREATE UNIQUE INDEX artifact_claims_live_{scope} ON artifact_claims({where}) "
            f"WHERE released_at IS NULL AND {applies}"
        )
        op.execute(
            f"CREATE UNIQUE INDEX artifact_claims_epoch_{scope} "
            f"ON artifact_claims({where}, epoch) WHERE {applies}"
        )
    op.execute(
        "CREATE INDEX artifact_claims_scan ON artifact_claims(repository, kind, namespace) "
        "WHERE released_at IS NULL"
    )
    op.execute(
        "CREATE INDEX artifact_claims_holder ON artifact_claims(holder) WHERE released_at IS NULL"
    )
    op.execute(
        "CREATE INDEX artifact_claims_expiry ON artifact_claims(lease_expires_at) "
        "WHERE released_at IS NULL"
    )


def downgrade() -> None:
    raise RuntimeError("Artifact claims cannot be downgraded; restore a verified backup")
