#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Freeze per-verdict submission counts with every closed Arena problem set.

The class-wide report measures accepted *problems*, and teachers also need the
distribution of *submissions* by verdict. Counting that live would drift from the
frozen AC column as soon as a problem is purged or a submission is rejudged after
the deadline, so the counts are written while a set is being frozen:

  - ``arena_problem_set_verdict_count_snapshots`` holds one row per
    (problem set, student, snapshot problem, verdict) with the number of judged
    submissions that ended in that verdict. It hangs off the membership snapshot
    exactly like ``arena_problem_set_result_snapshots``, so a purge -- which only
    nulls the membership's live ``problem_id`` -- keeps the counts, and deleting a
    student takes theirs away with them.
  - ``arena_problem_sets.verdict_counts_frozen_at`` records when a set's counts
    were frozen. It is what distinguishes "frozen, with no submission at all"
    from "no frozen counts", which the report renders as an empty block.

Existing frozen sets keep a NULL marker and therefore no block. Whoever needs
their numbers runs the backfill script described in
``MIGRATE_BEFORE_v24.0.0.md``, which rebuilds a set's counts from the submissions
still present and keeps them only when they reproduce the frozen best verdict of
every (student, problem).

The table is written once, in bulk, at closure and deleted only when a
reopening discards the rest of the snapshot -- no retention loop prunes it and no
per-submission writer touches it -- so the stock autovacuum settings apply and no
per-table parameters are set here.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610110001"
down_revision: str | Sequence[str] | None = "202610100001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the frozen verdict-count table and the set's counts marker."""
    op.add_column(
        "arena_problem_sets", sa.Column("verdict_counts_frozen_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_table(
        "arena_problem_set_verdict_count_snapshots",
        sa.Column(
            "problem_set_id",
            sa.String(36),
            sa.ForeignKey("arena_problem_sets.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("arena_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("snapshot_problem_key", sa.String(36), primary_key=True),
        sa.Column("final_verdict", sa.String(32), primary_key=True),
        sa.Column("submission_count", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["problem_set_id", "snapshot_problem_key"],
            [
                "arena_problem_set_membership_snapshots.problem_set_id",
                "arena_problem_set_membership_snapshots.snapshot_problem_key",
            ],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    """Remove the frozen verdict counts and the marker that announces them."""
    op.drop_table("arena_problem_set_verdict_count_snapshots")
    op.drop_column("arena_problem_sets", "verdict_counts_frozen_at")
