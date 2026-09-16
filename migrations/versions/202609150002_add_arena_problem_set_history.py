#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add durable Arena problem-set history.

The append-once historical tables are low-churn and do not need tightened
per-table autovacuum settings. Elapsed sets freeze at their stored deadline;
legacy snapshots use their earliest snapshot timestamp. Open sets without a
deadline or snapshot remain unfrozen.
"""

import sqlalchemy as sa
from alembic import op

revision = "202609150002"
down_revision = "202609150001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add self-contained closed-set membership and result snapshots."""
    op.add_column("arena_problem_sets", sa.Column("membership_frozen_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "arena_problem_set_membership_snapshots",
        sa.Column(
            "problem_set_id",
            sa.String(36),
            sa.ForeignKey("arena_problem_sets.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("snapshot_problem_key", sa.String(36), primary_key=True),
        sa.Column("problem_id", sa.String(36), sa.ForeignKey("arena_problems.id", ondelete="SET NULL"), nullable=True),
        sa.Column("arena_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("snapshot_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_arena_problem_set_membership_snapshots_problem_id",
        "arena_problem_set_membership_snapshots",
        ["problem_id"],
    )
    op.create_table(
        "arena_problem_set_result_snapshots",
        sa.Column("problem_set_id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("arena_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("snapshot_problem_key", sa.String(36), primary_key=True),
        sa.Column("best_verdict", sa.String(32), nullable=True),
        sa.Column("rating", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["problem_set_id", "snapshot_problem_key"],
            [
                "arena_problem_set_membership_snapshots.problem_set_id",
                "arena_problem_set_membership_snapshots.snapshot_problem_key",
            ],
            ondelete="CASCADE",
        ),
    )
    op.execute(
        """
        UPDATE arena_problem_sets
        SET membership_frozen_at = deadline
        WHERE deadline IS NOT NULL AND deadline <= CURRENT_TIMESTAMP
        """
    )
    op.execute(
        """
        UPDATE arena_problem_sets AS ps
        SET membership_frozen_at = CASE
            WHEN ps.membership_frozen_at IS NULL THEN snapshots.snapshot_at
            ELSE LEAST(ps.membership_frozen_at, snapshots.snapshot_at)
        END
        FROM (
            SELECT problem_set_id, MIN(snapshot_at) AS snapshot_at
            FROM arena_problem_set_user_snapshots
            GROUP BY problem_set_id
        ) AS snapshots
        WHERE snapshots.problem_set_id = ps.id
        """
    )
    op.execute(
        """
        INSERT INTO arena_problem_set_membership_snapshots
            (problem_set_id, snapshot_problem_key, problem_id, arena_number, title, snapshot_at)
        SELECT links.problem_set_id, problems.id, problems.id, problems.arena_number,
               problems.title, ps.membership_frozen_at
        FROM arena_problem_set_problems AS links
        JOIN arena_problem_sets AS ps ON ps.id = links.problem_set_id
        JOIN arena_problems AS problems ON problems.id = links.problem_id
        WHERE ps.membership_frozen_at IS NOT NULL
        """
    )
    op.execute(
        """
        INSERT INTO arena_problem_set_result_snapshots
            (problem_set_id, user_id, snapshot_problem_key, best_verdict, rating)
        SELECT membership.problem_set_id,
               participants.user_id,
               membership.snapshot_problem_key,
               best.best_verdict,
               CASE WHEN best.best_verdict = 'AC'
                    THEN COALESCE(old.rating, ratings.rating, 0)
                    ELSE NULL
               END
        FROM arena_problem_set_membership_snapshots AS membership
        JOIN (
            SELECT DISTINCT problem_set_id, user_id
            FROM arena_submissions
            WHERE problem_set_id IS NOT NULL
        ) AS participants ON participants.problem_set_id = membership.problem_set_id
        LEFT JOIN LATERAL (
            SELECT active.final_verdict AS best_verdict
            FROM arena_submissions AS submissions
            JOIN LATERAL (
                SELECT judgments.final_verdict
                FROM arena_submission_judgments AS judgments
                WHERE judgments.submission_id = submissions.id
                  AND judgments.status <> 'SUPERSEDED'
                ORDER BY judgments.created_at DESC
                LIMIT 1
            ) AS active ON TRUE
            WHERE submissions.problem_set_id = membership.problem_set_id
              AND submissions.user_id = participants.user_id
              AND submissions.problem_id = membership.problem_id
              AND active.final_verdict IS NOT NULL
            ORDER BY CASE active.final_verdict
                WHEN 'AC' THEN 7 WHEN 'PE' THEN 6 WHEN 'WA' THEN 5
                WHEN 'OLE' THEN 4 WHEN 'MLE' THEN 3 WHEN 'TLE' THEN 2
                WHEN 'RE' THEN 1 WHEN 'CE' THEN 0 ELSE -1
            END DESC
            LIMIT 1
        ) AS best ON TRUE
        LEFT JOIN arena_problem_set_problem_snapshots AS old
          ON old.problem_set_id = membership.problem_set_id
         AND old.user_id = participants.user_id
         AND old.problem_id = membership.problem_id
        LEFT JOIN arena_problem_ratings AS ratings ON ratings.problem_id = membership.problem_id
        """
    )


def downgrade() -> None:
    """Remove durable problem-set history."""
    op.drop_table("arena_problem_set_result_snapshots")
    op.drop_index(
        "ix_arena_problem_set_membership_snapshots_problem_id",
        table_name="arena_problem_set_membership_snapshots",
    )
    op.drop_table("arena_problem_set_membership_snapshots")
    op.drop_column("arena_problem_sets", "membership_frozen_at")
