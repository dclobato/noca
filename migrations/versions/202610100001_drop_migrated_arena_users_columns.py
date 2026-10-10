#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Drop the arena_users columns that moved to the rating, auth-state and AI-credit tables.

Contract step of the expand/contract split started by revisions ``202610050001``
to ``202610050003``. Readers and writers already use ``arena_user_ratings``,
``arena_user_auth_state`` and ``arena_user_ai_credits``; the old ``arena_users``
columns are stale by definition once the writers switched, so no value equality
against them is required.

The upgrade refuses to run while any user lacks a row in one of the new tables:
after the DROP the old columns are the only other copy of that state.

The downgrade applies the same completeness check, then recreates the columns
with their original types, defaults and nullability and copies the *current*
values of the three tables back, so a rollback to code that predates the split
keeps ``session_version``, OTP replay protection, the forced-password-change
flag and the credit balance. A user without a row would otherwise come back with
``session_version = 0`` and no pending forced change, which can revalidate a
revoked JWT, so the downgrade refuses instead of defaulting. The new tables are
left untouched. Writers must be stopped for the whole rollback.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610100001"
down_revision: str | Sequence[str] | None = "202610050003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (source table, columns moved from arena_users into it).
_MOVED: dict[str, tuple[str, ...]] = {
    "arena_user_ratings": (
        "user_rating",
        "solved_problems",
        "dta_rating_update",
        "current_streak",
        "longest_streak",
        "last_ac_date",
    ),
    "arena_user_auth_state": (
        "ultimo_login",
        "ultimo_otp",
        "session_version",
        "precisa_trocar_senha",
        "dta_marcacao_troca_senha",
    ),
    "arena_user_ai_credits": ("ai_backend_credits",),
}


def _original_columns() -> list[sa.Column]:
    """Build the arena_users columns as they existed before the split.

    Returns:
        list[sa.Column]: Column definitions in the order they are re-added.
    """
    return [
        sa.Column(
            "ultimo_login",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp of the most recent successful login",
        ),
        sa.Column(
            "ai_backend_credits",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Number of AI credits available to use backend API Key",
        ),
        sa.Column(
            "ultimo_otp",
            sa.String(6),
            nullable=True,
            comment="Last used OTP code; prevents replay attacks within the same time window",
        ),
        sa.Column(
            "precisa_trocar_senha",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="Forces a password change on the next login",
        ),
        sa.Column(
            "dta_marcacao_troca_senha",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when the forced password change flag was set",
        ),
        sa.Column(
            "session_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Incremented on each password change; JWT tokens carrying an older version are rejected",
        ),
        sa.Column(
            "dta_rating_update",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when the user's rating was computed",
        ),
        sa.Column(
            "user_rating",
            sa.Integer(),
            nullable=True,
            server_default=sa.text("0"),
            comment="User's rating computed",
        ),
        sa.Column(
            "solved_problems",
            sa.Integer(),
            nullable=True,
            server_default=sa.text("0"),
            comment="Number of problems solved",
        ),
        sa.Column(
            "current_streak",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Consecutive solve-day streak ending at last_ac_date; recomputed by the rating badge loop",
        ),
        sa.Column(
            "longest_streak",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Longest consecutive solve-day run ever achieved; basis for STRIKE badges",
        ),
        sa.Column(
            "last_ac_date",
            sa.Date(),
            nullable=True,
            comment="Local-timezone date of the user's most recent accepted submission (badge streaks)",
        ),
    ]


def _require_complete_state(action: str, consequence: str) -> None:
    """Abort unless every user has a row in each of the three state tables.

    Args:
        action: What the migration is about to do, for the error message.
        consequence: Why a missing row makes that unsafe, for the error message.

    Raises:
        RuntimeError: When any user lacks a row in one of the tables.
    """
    bind = op.get_bind()
    for table in _MOVED:
        missing = bind.execute(
            sa.text(
                f"SELECT count(*) FROM arena_users u LEFT JOIN {table} t ON t.user_id = u.id "  # noqa: S608
                "WHERE t.user_id IS NULL"
            )
        ).scalar_one()
        if missing:
            raise RuntimeError(
                f"{missing} arena_users row(s) have no row in {table}; refusing to {action}. {consequence} "
                "Repair them first (see MIGRATE_BEFORE_v23.2.0.md)."
            )


def upgrade() -> None:
    """Refuse to drop while a user lacks a row in a new table, then drop the 12 columns."""
    _require_complete_state("drop the old columns", "After the DROP there is no other copy of that state.")
    for columns in _MOVED.values():
        for column in columns:
            op.drop_column("arena_users", column)


def downgrade() -> None:
    """Refuse while a user lacks state, then recreate the columns and copy the current values back."""
    _require_complete_state(
        "recreate the old columns",
        "Defaults would restore session_version 0 and clear a pending forced password change, which can "
        "revalidate a revoked session.",
    )
    for column in _original_columns():
        op.add_column("arena_users", column)
    for table, columns in _MOVED.items():
        assignments = ", ".join(f"{column} = t.{column}" for column in columns)
        op.execute(
            f"UPDATE arena_users SET {assignments} "  # noqa: S608
            f"FROM {table} AS t WHERE t.user_id = arena_users.id"
        )
