#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add collection reference metadata and uploaded logos.

Existing collections retain empty descriptions until their next metadata save.
Collections are low-churn reference data; default autovacuum remains suitable.
Logo MIME and payload must have matching nullability; no presence flag is stored.
No new table or application-code backfill is required.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "202610230002"
down_revision: str = "202610230001"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Add metadata without changing collection identity or membership."""
    # Native column additions preserve referencing SET NULL relationships.
    op.add_column("arena_collections", sa.Column("url", sa.String(500), nullable=True))
    op.add_column("arena_collections", sa.Column("description", sa.Text(), nullable=False, server_default=""))
    op.add_column("arena_collections", sa.Column("logo_base64", sa.Text(), nullable=True))
    op.add_column("arena_collections", sa.Column("logo_thumbnail_base64", sa.Text(), nullable=True))
    op.add_column("arena_collections", sa.Column("logo_mime", sa.String(129), nullable=True))
    op.create_check_constraint(
        "ck_arena_collections_logo_pair", "arena_collections", "(logo_base64 IS NULL) = (logo_mime IS NULL)"
    )


def downgrade() -> None:
    """Remove metadata while retaining collections and linked problems."""
    # Native PostgreSQL DDL preserves referencing rows; rebuilding the parent
    # via batch mode would fire SET NULL on existing problem memberships.
    op.drop_constraint("ck_arena_collections_logo_pair", "arena_collections", type_="check")
    for name in ("logo_mime", "logo_thumbnail_base64", "logo_base64", "description", "url"):
        op.drop_column("arena_collections", name)
