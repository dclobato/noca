#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker attempt records and internal-failure case results (#381, #8).

1. Four ``*_output_checker_attempts`` tables -- Contest submission, Arena
   submission, solution test and profiling run -- hold one row per checker
   process attempt of the owner's last executed case (at most two rows).
2. The four per-case result tables gain ``internal_failure`` and a nullable
   ``verdict``: a case whose checker failed internally keeps its normal row --
   the contestant's aggregates and bounded excerpts -- without a verdict, since
   the failure belongs to the judge. A CHECK keeps the two in step.
3. ``profiling_case_results`` gains bounded contestant stdout/stderr excerpts,
   which every other per-case result table already has.
4. Arena's result table allows one row per (judgment, case) instead of one per
   judgment: an output-checker judgment stores every executed case. Standard and
   interactive judgments keep writing only their stopping case.

5. The validator rows copy the problem strategy with a composite foreign key.

Autovacuum: an attempt row is inserted for every checker attempt and every
attempt 1 deletes the previous case's rows, so each table churns in proportion
to the cases judged -- the same pattern as the interactive attempt tables, which
use these pipeline settings (``202607180003_tune_autovacuum``). PostgreSQL only.

Downgrade removes rows the old schema cannot hold: internal-failure result rows
(they have no verdict) and Arena AC rows (only an output-checker judgment writes
one; each judgment keeps its stopping row, the only one an older release wrote).

Every CHECK expression is copied as text so later application changes can never
alter what this revision does.

Revision ID: 202611210001
Revises: 202611070001
Create Date: 2026-11-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "202611210001"
down_revision: str | Sequence[str] | None = "202611070001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STRATEGY_COMMENT = "Copy of the problem's immutable strategy, fenced by a composite FK."

# (problem table, validator table, constraint prefix, unique-index name)
_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    ("problems", "problem_custom_validators", "problem_custom_validator", "uq_problems_id_validator_type"),
    (
        "arena_problems",
        "arena_problem_custom_validators",
        "arena_custom_validator",
        "uq_arena_problems_id_validator_type",
    ),
)

# (table, owner column, owner table, constraint prefix)
_ATTEMPT_TABLES: tuple[tuple[str, str, str, str], ...] = (
    ("submission_output_checker_attempts", "judgment_id", "submission_judgments", "submission_output_checker"),
    (
        "arena_submission_output_checker_attempts",
        "judgment_id",
        "arena_submission_judgments",
        "arena_submission_output_checker",
    ),
    (
        "solution_test_output_checker_attempts",
        "solution_test_run_id",
        "solution_test_runs",
        "solution_test_output_checker",
    ),
    ("profiling_output_checker_attempts", "profiling_run_id", "profiling_runs", "profiling_output_checker"),
)

_RESULT_TABLES = (
    "submission_test_results",
    "arena_submission_test_results",
    "solution_test_case_results",
    "profiling_case_results",
)

_FAILURE_REASONS = (
    "staging",
    "contract_exit",
    "undocumented_exit",
    "signal",
    "watchdog",
    "startup",
    "communication",
    "operational",
)

_INTERNAL_FAILURE_CHECK = "(verdict IS NULL) = (internal_failure = TRUE)"

_AUTOVACUUM = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_vacuum_threshold": "200",
    "autovacuum_analyze_scale_factor": "0.02",
    "autovacuum_analyze_threshold": "200",
}

_VERDICT_VALUES = ("AC", "PE", "WA", "TLE", "MLE", "OLE", "RE", "CE")


def _attempt_checks(prefix: str) -> list[tuple[str, str]]:
    """Return one attempt table's CHECK constraints, frozen as text."""
    reasons = ", ".join(f"'{value}'" for value in _FAILURE_REASONS)
    return [
        (f"ck_{prefix}_attempt_number", "attempt_number IN (1, 2)"),
        (f"ck_{prefix}_test_case_ordinal", "test_case_ordinal >= 1"),
        (f"ck_{prefix}_outcome_exclusive", "(checker_verdict IS NULL) <> (failure_reason IS NULL)"),
        (f"ck_{prefix}_checker_verdict", "checker_verdict IS NULL OR checker_verdict IN ('AC', 'WA', 'PE')"),
        (f"ck_{prefix}_failure_reason", f"failure_reason IS NULL OR failure_reason IN ({reasons})"),
        (
            f"ck_{prefix}_staging_has_no_process",
            "failure_reason IS NULL OR failure_reason <> 'staging' OR (exit_code IS NULL AND exit_signal IS NULL"
            " AND wall_time_ms IS NULL AND memory_kb IS NULL AND stdout_bytes IS NULL)",
        ),
        (f"ck_{prefix}_non_negative", "wall_time_ms >= 0 AND memory_kb >= 0 AND stdout_bytes >= 0"),
    ]


def _verdict_type(table: str) -> sa.types.TypeEngine[str]:
    """Return the existing verdict column type of ``table``."""
    if table == "arena_submission_test_results":
        return sa.String(length=10)
    return postgresql.ENUM(*_VERDICT_VALUES, name="verdict", create_type=False).with_variant(
        sa.String(length=3), "sqlite"
    )


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _create_attempt_table(name: str, owner_column: str, owner_table: str, prefix: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            owner_column,
            sa.String(length=36),
            sa.ForeignKey(f"{owner_table}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "test_case_ordinal", sa.Integer(), nullable=False, comment="1-based ordinal of the checked test case."
        ),
        sa.Column("attempt_number", sa.Integer(), nullable=False, comment="1, or 2 for the single retry."),
        sa.Column("exit_code", sa.Integer(), nullable=True, comment="Checker exit code; null without a clean exit."),
        sa.Column("exit_signal", sa.Integer(), nullable=True, comment="Signal that killed the checker, if any."),
        sa.Column("wall_time_ms", sa.Integer(), nullable=True),
        sa.Column("memory_kb", sa.Integer(), nullable=True),
        sa.Column(
            "stdout_bytes", sa.Integer(), nullable=True, comment="Total checker stdout bytes, beyond the cap too."
        ),
        sa.Column(
            "stdout_excerpt",
            sa.Text(),
            nullable=False,
            server_default="",
            comment="First 256 KiB of checker stdout, decoded with replacement, NUL removed.",
        ),
        sa.Column(
            "stdout_truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="Whether checker stdout exceeded the 256 KiB excerpt.",
        ),
        sa.Column(
            "stderr_excerpt",
            sa.Text(),
            nullable=False,
            server_default="",
            comment="First 16 KiB of checker stderr; no truncation flag by contract.",
        ),
        sa.Column(
            "checker_verdict", sa.String(length=4), nullable=True, comment="AC, WA or PE from a clean exit 0, 1 or 2."
        ),
        sa.Column("failure_reason", sa.String(length=32), nullable=True, comment="OutputCheckerFailureReason value."),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(owner_column, "attempt_number", name=f"uq_{prefix}_attempt"),
        *[sa.CheckConstraint(expression, name=check_name) for check_name, expression in _attempt_checks(prefix)],
    )
    op.create_index(f"ix_{name}_{owner_column}", name, [owner_column])
    if _is_postgresql():
        params = ", ".join(f"{key} = {value}" for key, value in _AUTOVACUUM.items())
        op.execute(f"ALTER TABLE {name} SET ({params})")


def _strategy_type() -> postgresql.ENUM:
    """Return the existing validation-strategy enum, never re-created."""
    return postgresql.ENUM("standard", "interactive", "checker", name="problemvalidatortype", create_type=False)


def _add_validator_strategy() -> None:
    """Add the strategy copy and composite foreign key to both validator tables."""
    for problem_table, validator_table, prefix, index_name in _DOMAINS:
        op.create_index(index_name, problem_table, ["id", "validator_type"], unique=True)
        with op.batch_alter_table(validator_table) as batch_op:
            batch_op.add_column(sa.Column("validator_type", _strategy_type(), nullable=True, comment=_STRATEGY_COMMENT))
        op.execute(
            sa.text(
                f"UPDATE {validator_table} SET validator_type = "  # noqa: S608 - fixed identifiers
                f"(SELECT p.validator_type FROM {problem_table} p WHERE p.id = {validator_table}.problem_id)"
            )
        )
        with op.batch_alter_table(validator_table) as batch_op:
            batch_op.alter_column(
                "validator_type", existing_type=_strategy_type(), nullable=False, existing_comment=_STRATEGY_COMMENT
            )
            batch_op.create_foreign_key(
                f"fk_{prefix}_strategy",
                problem_table,
                ["problem_id", "validator_type"],
                ["id", "validator_type"],
                ondelete="CASCADE",
            )


def _drop_validator_strategy() -> None:
    """Remove the composite foreign key and strategy copy from both tables."""
    for problem_table, validator_table, prefix, index_name in _DOMAINS:
        with op.batch_alter_table(validator_table) as batch_op:
            batch_op.drop_constraint(f"fk_{prefix}_strategy", type_="foreignkey")
            batch_op.drop_column("validator_type")
        op.drop_index(index_name, table_name=problem_table)


def upgrade() -> None:
    """Create the attempt tables and let result rows record an internal failure."""
    if _is_postgresql():
        _add_validator_strategy()
    for name, owner_column, owner_table, prefix in _ATTEMPT_TABLES:
        _create_attempt_table(name, owner_column, owner_table, prefix)

    for table in _RESULT_TABLES:
        with op.batch_alter_table(table) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "internal_failure",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                    comment="The output checker failed internally on this case; verdict is null.",
                )
            )
            if table == "profiling_case_results":
                batch_op.add_column(
                    sa.Column(
                        "stdout_excerpt",
                        sa.Text(),
                        nullable=True,
                        comment="Bounded contestant stdout of the last repetition.",
                    )
                )
                batch_op.add_column(
                    sa.Column("stderr_excerpt", sa.Text(), nullable=True, comment="Bounded contestant stderr.")
                )
            batch_op.alter_column("verdict", existing_type=_verdict_type(table), nullable=True)
            batch_op.create_check_constraint(f"ck_{table}_internal_failure", _INTERNAL_FAILURE_CHECK)
            if table == "arena_submission_test_results":
                batch_op.drop_constraint("uq_arena_submission_test_results_judgment", type_="unique")
                batch_op.create_unique_constraint(
                    "uq_arena_submission_test_results_case", ["judgment_id", "test_case_id"]
                )


def downgrade() -> None:
    """Drop the attempt tables and restore one verdict-bearing row per Arena judgment."""
    for table in _RESULT_TABLES:
        op.execute(sa.text(f"DELETE FROM {table} WHERE internal_failure = TRUE"))  # noqa: S608 - fixed names
    # Standard and interactive Arena judgments only ever write their non-AC
    # stopping case, so an AC row can only be a passed case of an output-checker
    # judgment; dropping them leaves each judgment with at most its stopping row.
    op.execute(sa.text("DELETE FROM arena_submission_test_results WHERE verdict = 'AC'"))
    for table in _RESULT_TABLES:
        with op.batch_alter_table(table) as batch_op:
            if table == "arena_submission_test_results":
                batch_op.drop_constraint("uq_arena_submission_test_results_case", type_="unique")
                batch_op.create_unique_constraint("uq_arena_submission_test_results_judgment", ["judgment_id"])
            batch_op.drop_constraint(f"ck_{table}_internal_failure", type_="check")
            batch_op.alter_column("verdict", existing_type=_verdict_type(table), nullable=False)
            if table == "profiling_case_results":
                batch_op.drop_column("stderr_excerpt")
                batch_op.drop_column("stdout_excerpt")
            batch_op.drop_column("internal_failure")

    for name, owner_column, _owner_table, _prefix in reversed(_ATTEMPT_TABLES):
        op.drop_index(f"ix_{name}_{owner_column}", table_name=name)
        op.drop_table(name)

    if _is_postgresql():
        _drop_validator_strategy()
