"""Add Arena similarity results and the closure generation of a problem set.

``arena_similarity_runs`` holds the final state of the similarity analysis of
one closed problem set, and ``arena_similarity_pairs`` the highest score of each
pair of users per problem with the two submissions that produced it (issue
#303). Both are derived data of one closure: reopening the set deletes them.

``arena_problem_sets.closure_generation`` counts reopenings. It is what makes
two closures of the same set distinguishable even when the set is empty or is
frozen again at the same instant, so a result computed for an earlier closure
is never accepted for a later one. Existing rows start at 0.

Autovacuum: the stock settings are kept on purpose. A run and its pairs are
written once, when a set closes, and are deleted only by rare administrative
events (reopening a set, deleting an account, purging a problem, deleting a
set). No loop updates or prunes them, so neither table has the dead-tuple
profile that ``202607180003`` tunes for.

The canonical-order check names the "C" collation, which only PostgreSQL has;
other dialects keep the portable ``<>`` check.

Revision ID: 202610130001
Revises: 202610120002
Create Date: 2026-10-13 15:00:00.000000
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610130001"
down_revision: str | Sequence[str] | None = "202610120002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUNS = "arena_similarity_runs"
_PAIRS = "arena_similarity_pairs"
_PAIR_INDEXES = ("problem_id", "user_low_id", "user_high_id", "submission_low_id", "submission_high_id")
_CANONICAL = "ck_arena_similarity_pairs_canonical"


def upgrade() -> None:
    """Add the closure generation and create the run and pair tables."""
    with op.batch_alter_table("arena_problem_sets") as batch:
        batch.add_column(
            sa.Column(
                "closure_generation",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
                comment=(
                    "Incremented each time the set is reopened, so two closures of one set never "
                    "share an identity even when they freeze at the same instant."
                ),
            )
        )
    op.create_table(
        _RUNS,
        sa.Column(
            "problem_set_id",
            sa.String(length=36),
            sa.ForeignKey("arena_problem_sets.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to arena_problem_sets; at most one run per set.",
        ),
        sa.Column("status", sa.String(length=16), nullable=False, comment="Final state: 'completed' or 'failed'."),
        sa.Column(
            "generation",
            sa.String(length=160),
            nullable=False,
            comment="Identity of the closure the analysis was computed for.",
        ),
        sa.Column(
            "membership_frozen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="The set's freeze instant when the run was published.",
        ),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, comment="When the submissions were loaded."
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False, comment="When the run was published."),
        sa.Column(
            "dolos_version", sa.String(length=32), nullable=True, comment="Dolos CLI version; NULL for a failed run."
        ),
        sa.Column(
            "engine_adapter_version",
            sa.Integer(),
            nullable=True,
            comment="similarity.engine ENGINE_ADAPTER_VERSION; NULL for a failed run.",
        ),
        sa.Column(
            "engine_parameters",
            sa.JSON(),
            nullable=True,
            comment="Effective Dolos configuration by property name; NULL for a failed run.",
        ),
        sa.Column(
            "analyzed_submission_count",
            sa.Integer(),
            nullable=False,
            comment="Submissions loaded for the analysis, whoever submitted them.",
        ),
        sa.Column(
            "unsupported_submission_count",
            sa.Integer(),
            nullable=False,
            comment="Loaded submissions ignored because their language has no parser.",
        ),
        sa.Column(
            "uncomparable_submission_count",
            sa.Integer(),
            nullable=False,
            comment="Analysed submissions that yielded no fingerprint and took part in no comparison.",
        ),
        sa.Column(
            "failure_code", sa.String(length=64), nullable=True, comment="Engine error class name of a failed run."
        ),
        sa.Column(
            "failure_message",
            sa.Text(),
            nullable=True,
            comment="Sanitised diagnostic of a failed run; never source code.",
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('completed', 'failed')", name="ck_arena_similarity_runs_status"),
        sa.CheckConstraint(
            "analyzed_submission_count >= 0 AND unsupported_submission_count >= 0 "
            "AND uncomparable_submission_count >= 0",
            name="ck_arena_similarity_runs_counts",
        ),
        sa.CheckConstraint(
            "status <> 'completed' OR (dolos_version IS NOT NULL AND engine_adapter_version IS NOT NULL "
            "AND engine_parameters IS NOT NULL AND failure_code IS NULL AND failure_message IS NULL)",
            name="ck_arena_similarity_runs_completed",
        ),
        sa.CheckConstraint(
            "status <> 'failed' OR failure_code IS NOT NULL",
            name="ck_arena_similarity_runs_failed",
        ),
    )
    op.create_table(
        _PAIRS,
        sa.Column(
            "problem_set_id",
            sa.String(length=36),
            sa.ForeignKey("arena_similarity_runs.problem_set_id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to the run; pairs exist only under a completed run.",
        ),
        sa.Column(
            "problem_id",
            sa.String(length=36),
            sa.ForeignKey("arena_problems.id", ondelete="CASCADE"),
            primary_key=True,
            comment="FK to arena_problems; purging the problem removes its pairs.",
        ),
        sa.Column(
            "user_low_id",
            sa.String(length=36),
            sa.ForeignKey("arena_users.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The participant that sorts first in code-point order.",
        ),
        sa.Column(
            "user_high_id",
            sa.String(length=36),
            sa.ForeignKey("arena_users.id", ondelete="CASCADE"),
            primary_key=True,
            comment="The participant that sorts last in code-point order.",
        ),
        sa.Column(
            "score",
            sa.Float(precision=53),
            nullable=False,
            comment="Raw Dolos similarity in [0, 1]; zero is a real result.",
        ),
        sa.Column(
            "submission_low_id",
            sa.String(length=36),
            sa.ForeignKey("arena_submissions.id", ondelete="CASCADE"),
            nullable=False,
            comment="Witness submitted by user_low_id.",
        ),
        sa.Column(
            "submission_high_id",
            sa.String(length=36),
            sa.ForeignKey("arena_submissions.id", ondelete="CASCADE"),
            nullable=False,
            comment="Witness submitted by user_high_id.",
        ),
        sa.ForeignKeyConstraint(
            ["problem_set_id", "problem_id"],
            [
                "arena_problem_set_membership_snapshots.problem_set_id",
                "arena_problem_set_membership_snapshots.snapshot_problem_key",
            ],
            ondelete="CASCADE",
            name="fk_arena_similarity_pairs_membership",
        ),
        sa.CheckConstraint("score >= 0 AND score <= 1", name="ck_arena_similarity_pairs_score"),
        sa.CheckConstraint("user_low_id <> user_high_id", name="ck_arena_similarity_pairs_distinct"),
    )
    for column in _PAIR_INDEXES:
        op.create_index(f"ix_arena_similarity_pairs_{column}", _PAIRS, [column])
    if op.get_bind().dialect.name == "postgresql":
        op.create_check_constraint(_CANONICAL, _PAIRS, 'user_low_id < user_high_id COLLATE "C"')


def downgrade() -> None:
    """Drop the pair and run tables and the closure generation."""
    for column in reversed(_PAIR_INDEXES):
        op.drop_index(f"ix_arena_similarity_pairs_{column}", table_name=_PAIRS)
    op.drop_table(_PAIRS)
    op.drop_table(_RUNS)
    with op.batch_alter_table("arena_problem_sets") as batch:
        batch.drop_column("closure_generation")
