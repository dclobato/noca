#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Record rejudge requester and links without inferring legacy identities.

Adds metadata to an existing append-only audit table, not a new high-churn
or retention-pruned table. Existing autovacuum policy is unchanged.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "202610290001"
down_revision: str = "202610280001"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Add nullable request metadata and mutually exclusive actor identities."""
    with op.batch_alter_table("submission_judgment_audit") as batch:
        batch.add_column(sa.Column("actor_uberadmin_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("related_judgment_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("source_batch_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("request_origin", sa.String(24), nullable=True))
        for column, target in (
            ("actor_uberadmin_id", "uber_admins"),
            ("related_judgment_id", "submission_judgments"),
            ("source_batch_id", "problem_limit_change_batches"),
        ):
            batch.create_foreign_key(f"fk_judgment_audit_{column}", target, [column], ["id"], ondelete="SET NULL")
        for column in ("actor_uberadmin_id", "related_judgment_id", "source_batch_id"):
            batch.create_index(f"ix_submission_judgment_audit_{column}", [column])
        batch.create_check_constraint(
            "ck_judgment_audit_actor_exclusive", "actor_user_id IS NULL OR actor_uberadmin_id IS NULL"
        )
        batch.create_check_constraint(
            "ck_judgment_audit_origin",
            "request_origin IS NULL OR request_origin IN ('individual', 'limit_change_batch')",
        )


def downgrade() -> None:
    """Remove request metadata, leaving existing audit rows intact."""
    with op.batch_alter_table("submission_judgment_audit") as batch:
        batch.drop_constraint("ck_judgment_audit_origin", type_="check")
        batch.drop_constraint("ck_judgment_audit_actor_exclusive", type_="check")
        for column in ("actor_uberadmin_id", "related_judgment_id", "source_batch_id"):
            batch.drop_index(f"ix_submission_judgment_audit_{column}")
        for column in ("actor_uberadmin_id", "related_judgment_id", "source_batch_id"):
            batch.drop_constraint(f"fk_judgment_audit_{column}", type_="foreignkey")
        for column in ("request_origin", "source_batch_id", "related_judgment_id", "actor_uberadmin_id"):
            batch.drop_column(column)
