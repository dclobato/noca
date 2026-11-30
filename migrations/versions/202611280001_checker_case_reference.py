#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add private checker reference sizes to both test-case tables."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280001"
down_revision: str | Sequence[str] | None = "202611250001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("test_cases", "arena_test_cases")


def upgrade() -> None:
    """Add independent nullable reference sizes, without converting cases."""
    for table in _TABLES:
        op.add_column(table, sa.Column("reference_size_bytes", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Remove the reference metadata columns."""
    for table in reversed(_TABLES):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("reference_size_bytes")
