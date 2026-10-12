#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Require positive frozen submission counts and known verdicts.

Revision ID: 202610110002
Revises: 202610110001

Keep this separate so databases that already applied the count-table migration
receive the constraints without rebuilding their historical snapshots.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "202610110002"
down_revision: str | Sequence[str] | None = "202610110001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Reject zero/negative counts and verdicts outside the judged outcomes."""
    with op.batch_alter_table("arena_problem_set_verdict_count_snapshots") as batch_op:
        batch_op.create_check_constraint("ck_arena_problem_set_verdict_counts_positive", "submission_count > 0")
        batch_op.create_check_constraint(
            "ck_arena_problem_set_verdict_counts_verdict",
            "final_verdict IN ('AC', 'PE', 'WA', 'TLE', 'MLE', 'OLE', 'RE', 'CE')",
        )


def downgrade() -> None:
    """Remove the checks while preserving frozen submission counts."""
    with op.batch_alter_table("arena_problem_set_verdict_count_snapshots") as batch_op:
        batch_op.drop_constraint("ck_arena_problem_set_verdict_counts_verdict", type_="check")
        batch_op.drop_constraint("ck_arena_problem_set_verdict_counts_positive", type_="check")
