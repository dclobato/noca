"""Add the Google name source to Arena Google identities.

``google_name`` keeps the last valid name claim, ``use_google_name`` records the
user's choice, and ``manual_name`` keeps the typed name while Google is the
source. The choice is materialized in ``arena_users.nome``, so no read path
changes (issue #281).

Existing identities start with the choice off and both strings null: old claims
are not reconstructed, and a Google name becomes available on the next valid
login. The downgrade restores every kept manual name before dropping the
columns, so no account is left carrying a Google name it can no longer leave.

Autovacuum: Google identity rows remain low-churn account metadata, touched at
most once per Google login. No per-table policy is warranted.

Revision ID: 202610120001
Revises: 202610110004
Create Date: 2026-10-12
"""

#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610120001"
down_revision: str | Sequence[str] | None = "202610110004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "arena_user_google_identities"
_CONSTRAINT = "ck_arena_user_google_identities_name_source"


def upgrade() -> None:
    """Add the Google name claim, the source choice and the manual-name backup."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(
            sa.Column(
                "google_name",
                sa.String(length=120),
                nullable=True,
                comment=(
                    "Last valid, normalized OpenID Connect name claim. A missing, blank or over-long "
                    "claim leaves the previous value in place."
                ),
            )
        )
        batch_op.add_column(
            sa.Column(
                "use_google_name",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
                comment="Whether arena_users.nome is kept equal to google_name on each Google login.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "manual_name",
                sa.String(length=120),
                nullable=True,
                comment="The name the user typed, kept only while use_google_name is true so it can be restored.",
            )
        )
        batch_op.create_check_constraint(
            _CONSTRAINT,
            "(use_google_name AND manual_name IS NOT NULL AND google_name IS NOT NULL) "
            "OR (NOT use_google_name AND manual_name IS NULL)",
        )


def downgrade() -> None:
    """Restore kept manual names, then remove the Google name source."""
    op.execute(
        sa.text(
            "UPDATE arena_users SET nome = ("
            "SELECT i.manual_name FROM arena_user_google_identities i WHERE i.user_id = arena_users.id"
            ") WHERE id IN ("
            "SELECT i.user_id FROM arena_user_google_identities i "
            "WHERE i.use_google_name AND i.manual_name IS NOT NULL"
            ")"
        )
    )
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CONSTRAINT, type_="check")
        batch_op.drop_column("manual_name")
        batch_op.drop_column("use_google_name")
        batch_op.drop_column("google_name")
