#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add Arena problem retirement state."""

import sqlalchemy as sa
from alembic import op

revision = "202609150001"
down_revision = "202609130001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the retirement timestamp and its state invariant."""
    op.add_column("arena_problems", sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_arena_problems_retired_at", "arena_problems", ["retired_at"])
    op.create_check_constraint(
        "ck_arena_problems_retired_disabled",
        "arena_problems",
        "retired_at IS NULL OR NOT enabled",
    )


def downgrade() -> None:
    """Remove Arena problem retirement state."""
    op.drop_constraint("ck_arena_problems_retired_disabled", "arena_problems", type_="check")
    op.drop_index("ix_arena_problems_retired_at", table_name="arena_problems")
    op.drop_column("arena_problems", "retired_at")
