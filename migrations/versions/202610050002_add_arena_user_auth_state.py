#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Move login, OTP, session-version and forced-change state into arena_user_auth_state.

Expand step: creates the table and copies every user's values exactly, so
``session_version`` is neither reset nor renumbered and existing JWTs keep their
validity (revoked sessions stay rejected). The old ``arena_users`` columns stay
in place and unused until the follow-up contract migration drops them;
``arena_users.updated_at`` is never touched here.

Autovacuum: every login, OTP use and session invalidation updates a row, so the
table is high churn and gets tightened per-table settings.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610050002"
down_revision: str | Sequence[str] | None = "202610050001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Copies every user's current values; also used by the runbook's final copy and the tests.
COPY_SQL = (
    "INSERT INTO arena_user_auth_state "
    "(user_id, ultimo_login, ultimo_otp, session_version, precisa_trocar_senha, dta_marcacao_troca_senha) "
    "SELECT id, ultimo_login, ultimo_otp, session_version, precisa_trocar_senha, dta_marcacao_troca_senha "
    "FROM arena_users"
)

_AUTOVACUUM = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "200",
    "autovacuum_analyze_scale_factor": "0.02",
    "autovacuum_analyze_threshold": "200",
}


def upgrade() -> None:
    """Create arena_user_auth_state and copy the existing values."""
    op.create_table(
        "arena_user_auth_state",
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column(
            "ultimo_login",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp of the most recent successful login",
        ),
        sa.Column(
            "ultimo_otp",
            sa.String(6),
            nullable=True,
            comment="Last used OTP code; prevents replay attacks within the same time window",
        ),
        sa.Column(
            "session_version",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Incremented on each password change or session invalidation; JWT tokens carrying an older "
            "version are rejected",
        ),
        sa.Column(
            "precisa_trocar_senha",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="Forces a password change on the next login",
        ),
        sa.Column(
            "dta_marcacao_troca_senha",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Timestamp when the forced password change flag was set",
        ),
        sa.CheckConstraint(
            "session_version >= 0 AND session_version < 65536", name="ck_arena_user_auth_state_session_version"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["arena_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
        comment="Login, OTP-replay, session-version and forced-password-change state per user; kept apart from "
        "arena_users so these frequent writes leave the account row and its updated_at untouched.",
    )
    op.execute(COPY_SQL)
    params = ", ".join(f"{key} = {value}" for key, value in _AUTOVACUUM.items())
    op.execute(f"ALTER TABLE arena_user_auth_state SET ({params})")


def downgrade() -> None:
    """Copy the values back into the still-present arena_users columns and drop the table."""
    op.execute(
        "UPDATE arena_users SET "
        "ultimo_login = a.ultimo_login, ultimo_otp = a.ultimo_otp, session_version = a.session_version, "
        "precisa_trocar_senha = a.precisa_trocar_senha, dta_marcacao_troca_senha = a.dta_marcacao_troca_senha "
        "FROM arena_user_auth_state AS a WHERE a.user_id = arena_users.id"
    )
    op.drop_table("arena_user_auth_state")
