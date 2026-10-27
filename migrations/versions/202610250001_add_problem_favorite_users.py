#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Cache each problem's favorite count on its rating row.

The rating cycle rewrites ``favorite_users`` from ``arena_problem_favorites``
(owner included) in the same UPDATE that already rewrites the solver stats.
The upgrade backfills existing rating rows so lists do not show zero until the
first cycle after deploy; problems without a rating row get one, and their
count, on the next cycle.

``arena_problem_ratings`` keeps one row per problem. The cycle rewrites its
stats and the submission path increments its own counters; the new value adds
no writes of its own, so default autovacuum remains suitable.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "202610250001"
down_revision: str = "202610230002"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Add the cached favorite count and backfill it from current favorites."""
    op.add_column(
        "arena_problem_ratings",
        sa.Column("favorite_users", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_arena_problem_ratings_favorite_users", "arena_problem_ratings", "favorite_users >= 0"
    )
    op.execute(
        sa.text(
            "UPDATE arena_problem_ratings SET favorite_users = ("
            "SELECT count(*) FROM arena_problem_favorites "
            "WHERE arena_problem_favorites.problem_id = arena_problem_ratings.problem_id)"
        )
    )


def downgrade() -> None:
    """Drop the cached favorite count; lists would need the live aggregate back."""
    op.drop_constraint("ck_arena_problem_ratings_favorite_users", "arena_problem_ratings", type_="check")
    op.drop_column("arena_problem_ratings", "favorite_users")
