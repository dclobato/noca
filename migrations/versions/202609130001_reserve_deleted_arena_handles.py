#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reserve deleted Arena usernames permanently.

This append-only, low-churn table has no retention reaper and needs no tightened
autovacuum settings. It deliberately retains neither email nor a user FK.
"""

import sqlalchemy as sa
from alembic import op

revision = "202609130001"
down_revision = "202609100002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the minimal deleted-handle registry."""
    op.create_table(
        "arena_username_reservations",
        sa.Column("username", sa.String(64), primary_key=True),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    """Remove reservations, making deleted handles available again."""
    op.drop_table("arena_username_reservations")
