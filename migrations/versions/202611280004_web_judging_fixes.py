#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Persist in-progress fixing and its pre-fix accepted teams (#389).

A fix is rare, but it can insert and delete its entire team baseline in one
transaction. Tune vacuum on the baseline table to keep that churn bounded.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280004"
down_revision: str | Sequence[str] | None = "202611280003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create in-progress fix rows and the baseline they own."""
    op.create_table(
        "judging_fixes",
        sa.Column("event_id", sa.String(36), sa.ForeignKey("contest_events.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("problem_id", sa.String(36), sa.ForeignKey("problems.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), nullable=False),
    )
    op.create_index("ix_judging_fixes_problem_id", "judging_fixes", ["problem_id"])
    op.create_table(
        "judging_fix_accepted_teams",
        sa.Column(
            "event_id", sa.String(36), sa.ForeignKey("judging_fixes.event_id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("team_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE judging_fixes SET (autovacuum_vacuum_scale_factor = 0.05)")
        op.execute("ALTER TABLE judging_fix_accepted_teams SET (autovacuum_vacuum_scale_factor = 0.05)")


def downgrade() -> None:
    """Remove operational state while retaining the historical events."""
    op.drop_table("judging_fix_accepted_teams")
    op.drop_table("judging_fixes")
