#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add durable recovery state for Arena judge infrastructure failures.

The existing judgment table is already high churn and already receives the
repository's tightened autovacuum settings. Adding recovery columns does not
create another table or retention loop.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202609180001"
down_revision: str | Sequence[str] | None = "202609150002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add bounded-retry and operator-hold metadata."""
    with op.batch_alter_table("arena_submission_judgments") as batch_op:
        batch_op.add_column(sa.Column("operational_attempt_count", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("last_operational_reason", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("retry_not_before", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("held_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("hold_reason", sa.String(32), nullable=True))


def downgrade() -> None:
    """Remove Arena infrastructure-recovery metadata."""
    with op.batch_alter_table("arena_submission_judgments") as batch_op:
        batch_op.drop_column("hold_reason")
        batch_op.drop_column("held_at")
        batch_op.drop_column("retry_not_before")
        batch_op.drop_column("last_operational_reason")
        batch_op.drop_column("operational_attempt_count")
