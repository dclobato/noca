#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add durable recovery state for Web judge infrastructure failures.

Mirrors the Arena columns on ``submission_judgments``, which already receives
the repository's tightened autovacuum settings, so no table or retention loop
is added. The attempt counter is backfilled once from the audit log (one
STATUS_CHANGE to DISPATCHED per claim). A judgment that is mid-flight but has
no such audit row has an unknown budget: it is held as ``budget_unknown`` for
an operator instead of being given a fresh budget.

``last_progress_at`` is the attempt's durable progress checkpoint, which lets a
claim refused for budget tell an abandoned last attempt from a healthy one
without trusting disposable Valkey state or best-effort diagnostics. Existing
live, unheld judgments receive a full grace period (the migration's timestamp)
instead of an old ``started_at`` that would read as abandonment. No index is
needed: recovery locks the row by primary key, and the per-table autovacuum
settings already cover the extra updates.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610300001"
down_revision: str | Sequence[str] | None = "202610290001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RECOVERABLE = "status IN ('QUEUED', 'DISPATCHED', 'JUDGING') AND held_at IS NULL"


def upgrade() -> None:
    """Add bounded-retry and operator-hold metadata, then backfill the budget."""
    with op.batch_alter_table("submission_judgments") as batch_op:
        batch_op.add_column(sa.Column("operational_attempt_count", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("last_operational_reason", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("retry_not_before", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("held_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("hold_reason", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_submission_judgments_recoverable",
        "submission_judgments",
        ["status", "retry_not_before"],
        postgresql_where=sa.text(_RECOVERABLE),
        sqlite_where=sa.text(_RECOVERABLE),
    )
    op.execute(
        sa.text(
            "UPDATE submission_judgments SET operational_attempt_count = ("
            "SELECT COUNT(*) FROM submission_judgment_audit a "
            "WHERE a.judgment_id = submission_judgments.id "
            "AND a.event_type = 'STATUS_CHANGE' AND a.to_status = 'DISPATCHED') "
            "WHERE status IN ('QUEUED', 'DISPATCHED', 'JUDGING')"
        )
    )
    op.execute(
        sa.text(
            "UPDATE submission_judgments SET held_at = CURRENT_TIMESTAMP, hold_reason = 'budget_unknown', "
            "attempt_token = NULL "
            "WHERE status IN ('DISPATCHED', 'JUDGING') AND operational_attempt_count = 0"
        )
    )
    op.execute(
        sa.text(
            "UPDATE submission_judgments SET last_progress_at = CURRENT_TIMESTAMP "
            "WHERE status IN ('QUEUED', 'DISPATCHED', 'JUDGING') AND held_at IS NULL"
        )
    )


def downgrade() -> None:
    """Remove Web infrastructure-recovery metadata."""
    op.drop_index("ix_submission_judgments_recoverable", table_name="submission_judgments")
    with op.batch_alter_table("submission_judgments") as batch_op:
        batch_op.drop_column("last_progress_at")
        batch_op.drop_column("hold_reason")
        batch_op.drop_column("held_at")
        batch_op.drop_column("retry_not_before")
        batch_op.drop_column("last_operational_reason")
        batch_op.drop_column("operational_attempt_count")
