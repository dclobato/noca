#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Support compiling Web fix candidates and handling balloon revocations.

Downgrade clears unpublished validated candidates and deletes revocation
tasks. PostgreSQL enum labels remain available, as in earlier enum migrations.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280005"
down_revision: str | Sequence[str] | None = "202611280004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "problem_custom_validators"
_CHECK = "ck_problem_custom_validator_candidate_complete"
_EMPTY = (
    "(candidate_language_id IS NULL AND candidate_source IS NULL AND candidate_token IS NULL "
    "AND candidate_state IS NULL AND candidate_compile_log IS NULL AND candidate_validated_at IS NULL)"
)


def _replace_check(*, validated: bool) -> None:
    """Leave Arena's constraint intact and change only the Web candidate rule."""
    state = "CAST(candidate_state AS text)" if op.get_bind().dialect.name == "postgresql" else "candidate_state"
    outcomes = (
        f"({state} = 'PENDING' AND candidate_compile_log IS NULL AND candidate_validated_at IS NULL) OR "
        f"({state} = 'INVALID' AND candidate_compile_log IS NOT NULL AND candidate_validated_at IS NOT NULL)"
    )
    if validated:
        outcomes += (
            f" OR ({state} = 'VALIDATED' AND candidate_compile_log IS NULL AND candidate_validated_at IS NOT NULL)"
        )
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_CHECK, type_="check")
        batch.create_check_constraint(
            _CHECK,
            _EMPTY + " OR (candidate_language_id IS NOT NULL AND candidate_source IS NOT NULL "
            f"AND candidate_token IS NOT NULL AND ({outcomes}))",
        )


def upgrade() -> None:
    """Introduce the new values and permit validated Web candidates."""
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE customvalidatorcandidatestate ADD VALUE IF NOT EXISTS 'VALIDATED'")
        op.execute("ALTER TYPE taskenum ADD VALUE IF NOT EXISTS 'REVOKE_BALLOON'")
    op.add_column("tasks", sa.Column("balloon_revoked", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.drop_index("ux_tasks_first_balloon_problem_id", table_name="tasks")
    where = sa.text("type = 'FIRST_BALLOON' AND NOT balloon_revoked")
    op.create_index(
        "ux_tasks_first_balloon_problem_id",
        "tasks",
        ["problem_id"],
        unique=True,
        sqlite_where=where,
        postgresql_where=where,
    )
    _replace_check(validated=True)


def downgrade() -> None:
    """Remove data that the older application cannot represent."""
    op.execute(
        sa.text(
            "UPDATE problem_custom_validators SET candidate_language_id = NULL, candidate_source = NULL, "
            "candidate_token = NULL, candidate_state = NULL, candidate_compile_log = NULL, "
            "candidate_validated_at = NULL "
            "WHERE CAST(candidate_state AS text) = :state"
        ).bindparams(state="VALIDATED")
    )
    op.execute(sa.text("DELETE FROM tasks WHERE CAST(type AS text) = :kind").bindparams(kind="REVOKE_BALLOON"))
    op.drop_index("ux_tasks_first_balloon_problem_id", table_name="tasks")
    # Old schema can preserve only a single first-balloon row per problem.
    op.execute("DELETE FROM tasks WHERE balloon_revoked")
    where = sa.text("type = 'FIRST_BALLOON'")
    op.create_index(
        "ux_tasks_first_balloon_problem_id",
        "tasks",
        ["problem_id"],
        unique=True,
        sqlite_where=where,
        postgresql_where=where,
    )
    op.drop_column("tasks", "balloon_revoked")
    _replace_check(validated=False)
