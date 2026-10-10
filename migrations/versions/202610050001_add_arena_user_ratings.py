#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Move rating and streak state out of arena_users into arena_user_ratings.

Expand step: creates the table and copies every user's values. The old
``arena_users`` columns stay in place and unused until the follow-up contract
migration drops them; ``arena_users.updated_at`` is never touched here.

Autovacuum: the rating loop upserts one row per user on every cycle, so the
table is high churn and gets tightened per-table settings. No index on
``user_rating`` is added: the leaderboard ranks every eligible user with a
window function, which scans the whole table regardless.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610050001"
down_revision: str | Sequence[str] | None = "202609180001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AUTOVACUUM = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "200",
    "autovacuum_analyze_scale_factor": "0.02",
    "autovacuum_analyze_threshold": "200",
}


def upgrade() -> None:
    """Create arena_user_ratings and copy the existing values."""
    op.create_table(
        "arena_user_ratings",
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column(
            "dta_rating_update",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when the user's rating was last recomputed; streak updates never change it",
        ),
        sa.Column(
            "user_rating",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=True,
            comment="User's rating computed by the rating loop",
        ),
        sa.Column(
            "solved_problems",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=True,
            comment="Number of problems solved, as counted by the rating loop",
        ),
        sa.Column(
            "current_streak",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Consecutive solve-day streak ending at last_ac_date; recomputed by the rating badge loop",
        ),
        sa.Column(
            "longest_streak",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Longest consecutive solve-day run ever achieved; basis for STRIKE badges",
        ),
        sa.Column(
            "last_ac_date",
            sa.Date(),
            nullable=True,
            comment="Local-timezone date of the user's most recent accepted submission (badge streaks)",
        ),
        sa.CheckConstraint("current_streak >= 0", name="ck_arena_user_ratings_current_streak"),
        sa.CheckConstraint("longest_streak >= 0", name="ck_arena_user_ratings_longest_streak"),
        sa.ForeignKeyConstraint(["user_id"], ["arena_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
        comment="Rating and streak state derived per user; kept apart from arena_users so worker writes leave "
        "account rows and their updated_at untouched.",
    )
    op.execute(
        "INSERT INTO arena_user_ratings "
        "(user_id, dta_rating_update, user_rating, solved_problems, current_streak, longest_streak, last_ac_date) "
        "SELECT id, dta_rating_update, user_rating, solved_problems, current_streak, longest_streak, last_ac_date "
        "FROM arena_users"
    )
    params = ", ".join(f"{key} = {value}" for key, value in _AUTOVACUUM.items())
    op.execute(f"ALTER TABLE arena_user_ratings SET ({params})")


def downgrade() -> None:
    """Copy the values back into the still-present arena_users columns and drop the table."""
    op.execute(
        "UPDATE arena_users SET "
        "dta_rating_update = r.dta_rating_update, user_rating = r.user_rating, "
        "solved_problems = r.solved_problems, current_streak = r.current_streak, "
        "longest_streak = r.longest_streak, last_ac_date = r.last_ac_date "
        "FROM arena_user_ratings AS r WHERE r.user_id = arena_users.id"
    )
    op.drop_table("arena_user_ratings")
