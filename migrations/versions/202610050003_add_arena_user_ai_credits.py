#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Move the AI credit balance out of arena_users into arena_user_ai_credits.

Expand step: creates the table, copies every user's balance and adds
``CHECK (ai_backend_credits >= 0)``. The old ``arena_users.ai_backend_credits``
column stays in place and unused until the follow-up contract migration drops it;
``arena_users.updated_at`` is never touched here.

Negative balances are never adjusted silently: if any exist the migration stops
and asks for an explicit reconciliation first.

Autovacuum: the balance changes only on top-ups, review requests and refunds,
which is low to moderate churn, so the table keeps the server defaults.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202610050003"
down_revision: str | Sequence[str] | None = "202610050002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Copies every user's current balance; also used by the runbook's final copy and the tests.
COPY_SQL = (
    "INSERT INTO arena_user_ai_credits (user_id, ai_backend_credits) SELECT id, ai_backend_credits FROM arena_users"
)


def upgrade() -> None:
    """Create arena_user_ai_credits and copy the existing balances."""
    bind = op.get_bind()
    negatives = bind.execute(sa.text("SELECT count(*) FROM arena_users WHERE ai_backend_credits < 0")).scalar_one()
    if negatives:
        raise RuntimeError(
            f"{negatives} arena_users row(s) have a negative ai_backend_credits balance. Reconcile them explicitly "
            "(and record the adjustment in arena_ai_credit_transactions) before migrating; they are not "
            "adjusted automatically. Find them with: SELECT id, ai_backend_credits FROM arena_users "
            "WHERE ai_backend_credits < 0;"
        )
    op.create_table(
        "arena_user_ai_credits",
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column(
            "ai_backend_credits",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Number of AI credits available to use backend API Key",
        ),
        sa.CheckConstraint("ai_backend_credits >= 0", name="ck_arena_user_ai_credits_balance_nonnegative"),
        sa.ForeignKeyConstraint(["user_id"], ["arena_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
        comment="AI backend credit balance per user; kept apart from arena_users so top-ups, consumption and "
        "refunds leave the account row and its updated_at untouched. History lives in "
        "arena_ai_credit_transactions.",
    )
    op.execute(COPY_SQL)


def downgrade() -> None:
    """Copy the balances back into the still-present arena_users column and drop the table."""
    op.execute(
        "UPDATE arena_users SET ai_backend_credits = c.ai_backend_credits "
        "FROM arena_user_ai_credits AS c WHERE c.user_id = arena_users.id"
    )
    op.drop_table("arena_user_ai_credits")
