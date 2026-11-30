#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Keep Web per-case results and snapshot ordinals after case removal (#389).

Deploy with Web and autojudge stopped before changing the result writer's key.
The existing result table already has churn-specific autovacuum settings.
Downgrade discards the detached results the earlier schema cannot represent.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "202611280006"
down_revision: str | Sequence[str] | None = "202611280005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RESULTS = "submission_test_results"
_FK_NAME = "submission_test_results_test_case_id_fkey"
_OLD_UNIQUE = "uq_submission_test_results_case"
_NEW_UNIQUE = "uq_submission_test_results_ordinal"
_ORDINAL_CHECK = "ck_submission_test_results_test_case_ordinal"
# SQLite reflects the case foreign key without a name (it was declared inline when
# the table was created); this convention gives it one the batch copy can drop.
_NAMING_CONVENTION = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}

_ORDINAL_COMMENT = "1-based ordinal of the case in the snapshot the judgment ran; immutable."
_CASE_ID_COMMENT = "Nulled when the test case is deleted; the judgment's history survives."


def _case_fk_name() -> str:
    """Return the name of the result table's foreign key on ``test_case_id``.

    PostgreSQL reports the name it was created with; SQLite reports ``None`` for an
    inline foreign key, which the batch naming convention then names.
    """
    for foreign_key in sa.inspect(op.get_bind()).get_foreign_keys(_RESULTS):
        if foreign_key["constrained_columns"] == ["test_case_id"]:
            if foreign_key.get("name"):
                return str(foreign_key["name"])
            return _NAMING_CONVENTION["fk"] % {
                "table_name": _RESULTS,
                "column_0_name": "test_case_id",
                "referred_table_name": "test_cases",
            }
    raise RuntimeError(f"{_RESULTS} has no foreign key on test_case_id")


def _lock_tables() -> None:
    """Acquire the DDL locks up front while Web and judge workers are stopped."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    previous = bind.exec_driver_sql("SELECT current_setting('lock_timeout')").scalar_one()
    bind.exec_driver_sql("SET LOCAL lock_timeout = '500ms'")
    try:
        bind.exec_driver_sql("LOCK TABLE test_cases, submission_test_results IN ACCESS EXCLUSIVE MODE")
    except sa.exc.DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if sqlstate != "55P03":
            raise
        raise RuntimeError(
            f"Revision {revision} could not lock the Web case-result tables within 500 ms. "
            "Stop Web and judge workers, then rerun the migration."
        ) from exc
    bind.execute(sa.text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})


def upgrade() -> None:
    """Keep judgment-time ordinals, survive case deletion and record snapshot provenance."""
    _lock_tables()
    op.add_column(_RESULTS, sa.Column("test_case_ordinal", sa.Integer(), nullable=True, comment=_ORDINAL_COMMENT))
    op.execute(
        sa.text(
            "UPDATE submission_test_results SET test_case_ordinal = ("
            "SELECT c.ordinal FROM test_cases c WHERE c.id = submission_test_results.test_case_id)"
        )
    )

    fk_name = _case_fk_name()
    with op.batch_alter_table(_RESULTS, naming_convention=_NAMING_CONVENTION) as batch_op:
        batch_op.alter_column("test_case_ordinal", existing_type=sa.Integer(), nullable=False)
        batch_op.create_check_constraint(_ORDINAL_CHECK, "test_case_ordinal >= 1")
        batch_op.drop_constraint(_OLD_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(_NEW_UNIQUE, ["judgment_id", "test_case_ordinal"])
        batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.alter_column(
            "test_case_id", existing_type=sa.String(length=36), nullable=True, comment=_CASE_ID_COMMENT
        )
        batch_op.create_foreign_key(_FK_NAME, "test_cases", ["test_case_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    """Restore the cascade, the per-case key and the old column set."""
    _lock_tables()
    op.execute(sa.text("DELETE FROM submission_test_results WHERE test_case_id IS NULL"))

    fk_name = _case_fk_name()
    with op.batch_alter_table(_RESULTS, naming_convention=_NAMING_CONVENTION) as batch_op:
        batch_op.drop_constraint(fk_name, type_="foreignkey")
        batch_op.alter_column(
            "test_case_id", existing_type=sa.String(length=36), nullable=False, existing_comment=_CASE_ID_COMMENT
        )
        batch_op.create_foreign_key(_FK_NAME, "test_cases", ["test_case_id"], ["id"], ondelete="CASCADE")
        batch_op.drop_constraint(_NEW_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(_OLD_UNIQUE, ["judgment_id", "test_case_id"])
        batch_op.drop_constraint(_ORDINAL_CHECK, type_="check")
        batch_op.drop_column("test_case_ordinal")
