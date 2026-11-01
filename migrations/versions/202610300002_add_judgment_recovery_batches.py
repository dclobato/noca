#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add failure-recovery batches and their audit origin.

Both tables are pruned: an abandoned ``PREPARED`` batch is deleted after a
retention period (and every batch with its contest), so they receive the
log-table autovacuum settings from ``202607180003_tune_autovacuum.py``. Rows are
written once at preparation and updated once at confirmation, so no other
tuning applies. ``submission_judgment_audit`` gains a link to the batch and a
third request origin; ``source_batch_id`` keeps referring only to limit-change
batches.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610300002"
down_revision: str | Sequence[str] | None = "202610300001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCHES = "judgment_recovery_batches"
_ITEMS = "judgment_recovery_batch_items"
_AUTOVACUUM = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "100",
    "autovacuum_vacuum_insert_scale_factor": "0.05",
    "autovacuum_analyze_scale_factor": "0.05",
    "autovacuum_analyze_threshold": "100",
}
_ORIGINS_BEFORE = "request_origin IS NULL OR request_origin IN ('individual', 'limit_change_batch')"
_ORIGINS_AFTER = (
    "request_origin IS NULL OR request_origin IN ('individual', 'limit_change_batch', 'failure_recovery_batch')"
)


def upgrade() -> None:
    """Create the batch tables, the audit link, and the new request origin."""
    op.create_table(
        _BATCHES,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("contest_id", sa.String(36), sa.ForeignKey("contests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "actor_uberadmin_id", sa.String(36), sa.ForeignKey("uber_admins.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("selection_mode", sa.String(16), nullable=False, comment="'rows' or 'all_filtered'."),
        sa.Column("filters", sa.JSON(), nullable=False, comment="Context only: the stored items define what runs."),
        sa.Column("status", sa.String(16), nullable=False, server_default="PREPARED"),
        sa.Column("reason", sa.String(500), nullable=True, comment="Justification, set when the batch is confirmed."),
        sa.Column("selected_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("recovered_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "actor_user_id IS NULL OR actor_uberadmin_id IS NULL", name="ck_judgment_recovery_actor_exclusive"
        ),
        sa.CheckConstraint("selection_mode IN ('rows', 'all_filtered')", name="ck_judgment_recovery_selection_mode"),
        sa.CheckConstraint("status IN ('PREPARED', 'COMPLETED')", name="ck_judgment_recovery_status"),
    )
    op.create_index(f"ix_{_BATCHES}_contest_id", _BATCHES, ["contest_id"])
    op.create_table(
        _ITEMS,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("batch_id", sa.String(36), sa.ForeignKey(f"{_BATCHES}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("submission_id", sa.String(36), sa.ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "origin_judgment_id",
            sa.String(36),
            sa.ForeignKey("submission_judgments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("observed_condition", sa.String(16), nullable=False, comment="'FAILED' or 'HELD' at preparation."),
        sa.Column("result", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("skip_reason", sa.String(32), nullable=True),
        sa.Column(
            "successor_judgment_id",
            sa.String(36),
            sa.ForeignKey("submission_judgments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.UniqueConstraint("batch_id", "submission_id", name="uq_judgment_recovery_item_submission"),
        sa.CheckConstraint("observed_condition IN ('FAILED', 'HELD')", name="ck_judgment_recovery_item_condition"),
        sa.CheckConstraint("result IN ('PENDING', 'RECOVERED', 'SKIPPED')", name="ck_judgment_recovery_item_result"),
    )
    op.create_index(f"ix_{_ITEMS}_batch_id", _ITEMS, ["batch_id"])
    with op.batch_alter_table("submission_judgment_audit") as batch:
        batch.add_column(sa.Column("recovery_batch_id", sa.String(36), nullable=True))
        batch.create_foreign_key(
            "fk_judgment_audit_recovery_batch_id", _BATCHES, ["recovery_batch_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index("ix_submission_judgment_audit_recovery_batch_id", ["recovery_batch_id"])
        batch.drop_constraint("ck_judgment_audit_origin", type_="check")
        batch.create_check_constraint("ck_judgment_audit_origin", _ORIGINS_AFTER)
    if op.get_bind().dialect.name == "postgresql":
        params = ", ".join(f"{key} = {value}" for key, value in _AUTOVACUUM.items())
        for table in (_BATCHES, _ITEMS):
            op.execute(f"ALTER TABLE {table} SET ({params})")


def downgrade() -> None:
    """Drop the batches; audit rows of the new origin keep no batch link and are relabeled individual."""
    op.execute(
        sa.text(
            "UPDATE submission_judgment_audit SET request_origin = 'individual' "
            "WHERE request_origin = 'failure_recovery_batch'"
        )
    )
    with op.batch_alter_table("submission_judgment_audit") as batch:
        batch.drop_constraint("ck_judgment_audit_origin", type_="check")
        batch.create_check_constraint("ck_judgment_audit_origin", _ORIGINS_BEFORE)
        batch.drop_index("ix_submission_judgment_audit_recovery_batch_id")
        batch.drop_constraint("fk_judgment_audit_recovery_batch_id", type_="foreignkey")
        batch.drop_column("recovery_batch_id")
    op.drop_index(f"ix_{_ITEMS}_batch_id", table_name=_ITEMS)
    op.drop_table(_ITEMS)
    op.drop_index(f"ix_{_BATCHES}_contest_id", table_name=_BATCHES)
    op.drop_table(_BATCHES)
