#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One definition of an output-checker attempt table, built once per owner.

Contest submissions, Arena submissions, solution tests and profiling runs each
keep their checker attempts in an identically shaped table, built here so the
four cannot drift apart. A row is one checker process attempt for one test case;
the contestant's own per-case result lives in the owner's normal result table,
so a checker retry never duplicates or replaces it.

An owner keeps only the attempts of its last executed case, at most two rows:
the writer clears every row when attempt 1 of a new case starts and replaces only
attempt 2 when it writes attempt 2.

A row carries either a clean checker verdict or a typed failure reason, never
both. A staging failure happened before any checker process existed, so its
process fields are all null.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

from shared.enumerations import OutputCheckerFailureReason

from ._base import _id_column, _utcnow

#: Clean checker verdicts: exit codes 0, 1 and 2.
CHECKER_VERDICTS: tuple[str, ...] = ("AC", "WA", "PE")

#: Process fields a staging-failure row must leave null.
PROCESS_COLUMNS: tuple[str, ...] = ("exit_code", "exit_signal", "wall_time_ms", "memory_kb", "stdout_bytes")


def _quoted(values: tuple[str, ...] | list[str]) -> str:
    """Return ``values`` as a SQL string-literal list."""
    return ", ".join(f"'{value}'" for value in values)


def output_checker_attempt_checks(prefix: str) -> list[tuple[str, str]]:
    """Return the ``(name, expression)`` CHECK constraints of one attempt table.

    The migration copies these expressions as text so later changes here can
    never alter what it does; the schema and migration tests compare the two.
    """
    reasons = [member.value for member in OutputCheckerFailureReason]
    staging = OutputCheckerFailureReason.STAGING.value
    null_process = " AND ".join(f"{column} IS NULL" for column in PROCESS_COLUMNS)
    return [
        (f"ck_{prefix}_attempt_number", "attempt_number IN (1, 2)"),
        (f"ck_{prefix}_test_case_ordinal", "test_case_ordinal >= 1"),
        (
            f"ck_{prefix}_outcome_exclusive",
            "(checker_verdict IS NULL) <> (failure_reason IS NULL)",
        ),
        (
            f"ck_{prefix}_checker_verdict",
            f"checker_verdict IS NULL OR checker_verdict IN ({_quoted(CHECKER_VERDICTS)})",
        ),
        (
            f"ck_{prefix}_failure_reason",
            f"failure_reason IS NULL OR failure_reason IN ({_quoted(reasons)})",
        ),
        (
            f"ck_{prefix}_staging_has_no_process",
            f"failure_reason IS NULL OR failure_reason <> '{staging}' OR ({null_process})",
        ),
        (
            f"ck_{prefix}_non_negative",
            "wall_time_ms >= 0 AND memory_kb >= 0 AND stdout_bytes >= 0",
        ),
    ]


def build_output_checker_attempt_table(
    metadata: MetaData,
    *,
    name: str,
    owner_column: str,
    owner_table: str,
    prefix: str,
) -> Table:
    """Build one owner's output-checker attempt table.

    Args:
        metadata: The ``MetaData`` the table belongs to.
        name: Table name.
        owner_column: Foreign-key column naming the owning judgment or run.
        owner_table: The owner's table; its ``id`` is referenced with ``CASCADE``.
        prefix: Constraint-name prefix, unique per table.

    Returns:
        Table: The attempt table.
    """
    return Table(
        name,
        metadata,
        _id_column(),
        Column(
            owner_column,
            String(36),
            ForeignKey(f"{owner_table}.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        Column("test_case_ordinal", Integer, nullable=False, comment="1-based ordinal of the checked test case."),
        Column("attempt_number", Integer, nullable=False, comment="1, or 2 for the single retry."),
        Column("exit_code", Integer, nullable=True, comment="Checker exit code; null without a clean exit."),
        Column("exit_signal", Integer, nullable=True, comment="Signal that killed the checker, if any."),
        Column("wall_time_ms", Integer, nullable=True),
        Column("memory_kb", Integer, nullable=True),
        Column("stdout_bytes", Integer, nullable=True, comment="Total checker stdout bytes, beyond the cap too."),
        Column(
            "stdout_excerpt",
            Text,
            nullable=False,
            server_default="",
            comment="First 256 KiB of checker stdout, decoded with replacement, NUL removed.",
        ),
        Column(
            "stdout_truncated",
            Boolean,
            nullable=False,
            server_default="0",
            comment="Whether checker stdout exceeded the 256 KiB excerpt.",
        ),
        Column(
            "stderr_excerpt",
            Text,
            nullable=False,
            server_default="",
            comment="First 16 KiB of checker stderr; no truncation flag by contract.",
        ),
        Column("checker_verdict", String(4), nullable=True, comment="AC, WA or PE from a clean exit 0, 1 or 2."),
        Column("failure_reason", String(32), nullable=True, comment="OutputCheckerFailureReason value."),
        Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
        UniqueConstraint(owner_column, "attempt_number", name=f"uq_{prefix}_attempt"),
        *[
            CheckConstraint(expression, name=check_name)
            for check_name, expression in output_checker_attempt_checks(prefix)
        ],
    )


#: CHECK tying a per-case result row's missing verdict to its internal-failure flag.
INTERNAL_FAILURE_CHECK = "(verdict IS NULL) = (internal_failure = TRUE)"


def internal_failure_column() -> Column[bool]:
    """Return the per-case result flag for a case whose checker failed internally.

    Such a case keeps its normal row -- the contestant's aggregates and bounded
    excerpts -- with a null verdict, because the failure belongs to the judge,
    not to the contestant.
    """
    return Column(
        "internal_failure",
        Boolean,
        nullable=False,
        server_default="0",
        comment="The output checker failed internally on this case; verdict is null.",
    )


def internal_failure_check(table_name: str) -> CheckConstraint:
    """Return the CHECK that a null verdict means, and only means, an internal failure."""
    return CheckConstraint(INTERNAL_FAILURE_CHECK, name=f"ck_{table_name}_internal_failure")
