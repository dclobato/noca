#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Diagnostics history of judgments, for both judge modes.

``judge_dispatches`` keeps one row per dispatch, opened as soon as the dispatch
claims its owner, so a requeue no longer erases how long earlier attempts
queued, ran, or were abandoned. ``judge_case_attempts`` keeps lightweight
metrics for every test-case attempt of a dispatch. ``judge_mode`` says which
pipeline ran: interactive rows carry bridge counters and phases, standard rows
leave them NULL (never zero) and carry the repetition count instead.
Conversations stay in the per-domain interactive attempt tables, which still
retain only the last executed case; these rows hold no protocol text.

A dispatch belongs to exactly one owner: a Contest judgment, an Arena
judgment, or a solution-test run. Both tables live at most as long as their
owner: the retention loop (``shared.services.judge_diagnostics_retention``,
#358) deletes an owner's whole history once its latest dispatch is older than
``NOCA_JUDGE_DIAGNOSTICS_RETENTION_DAYS`` and the owner has finished.
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    text,
)
from sqlalchemy import Enum as SAEnum

from shared.enumerations import (
    CaseFailureReason,
    CustomValidatorCrashReason,
    DispatchEndReason,
    DispatchState,
    JudgeMode,
    QueueEntrySource,
    Verdict,
)

from ._base import _id_column, metadata


def _in_values(column: str, values: list[str], *, nullable: bool = False) -> str:
    """Return a CHECK expression restricting ``column`` to ``values``."""
    allowed = ", ".join(f"'{value}'" for value in values)
    expression = f"{column} IN ({allowed})"
    return f"{column} IS NULL OR {expression}" if nullable else expression


judge_dispatches = Table(
    "judge_dispatches",
    metadata,
    _id_column(),
    Column(
        "submission_judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column(
        "arena_judgment_id",
        String(36),
        ForeignKey("arena_submission_judgments.id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column(
        "solution_test_run_id",
        String(36),
        ForeignKey("solution_test_runs.id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column("judge_mode", String(16), nullable=False, comment="interactive or standard."),
    Column("attempt_token", String(72), nullable=False, comment="Claim stamped by this dispatch."),
    Column("worker_id", String(200), nullable=True),
    Column("requeue_count", Integer, nullable=False, server_default="0"),
    Column(
        "queued_at",
        DateTime(timezone=True),
        nullable=False,
        comment="When the job entered the queue for this dispatch; see queued_at_source.",
    ),
    Column("queued_at_source", String(16), nullable=False),
    Column("dispatched_at", DateTime(timezone=True), nullable=False, comment="Owner started_at stamped at dispatch."),
    Column(
        "cases_started_at",
        DateTime(timezone=True),
        nullable=True,
        comment="When the case loop started; NULL when the dispatch ended before any case.",
    ),
    Column(
        "finished_at",
        DateTime(timezone=True),
        nullable=True,
        comment="Observed end of this dispatch; NULL while running or when it died unobserved.",
    ),
    Column("state", String(16), nullable=False),
    Column("end_reason", String(24), nullable=True),
    UniqueConstraint("attempt_token", name="uq_judge_dispatches_attempt_token"),
    CheckConstraint(
        "(CASE WHEN submission_judgment_id IS NULL THEN 0 ELSE 1 END"
        " + CASE WHEN arena_judgment_id IS NULL THEN 0 ELSE 1 END"
        " + CASE WHEN solution_test_run_id IS NULL THEN 0 ELSE 1 END) = 1",
        name="ck_judge_dispatches_single_owner",
    ),
    CheckConstraint(
        _in_values("judge_mode", [member.value for member in JudgeMode]),
        name="ck_judge_dispatches_judge_mode",
    ),
    CheckConstraint(
        _in_values("state", [member.value for member in DispatchState]),
        name="ck_judge_dispatches_state",
    ),
    CheckConstraint(
        _in_values("end_reason", [member.value for member in DispatchEndReason], nullable=True),
        name="ck_judge_dispatches_end_reason",
    ),
    CheckConstraint(
        _in_values("queued_at_source", [member.value for member in QueueEntrySource]),
        name="ck_judge_dispatches_queued_at_source",
    ),
    CheckConstraint("requeue_count >= 0", name="ck_judge_dispatches_requeue_count"),
    Index(
        "ix_judge_dispatches_submission_judgment",
        "submission_judgment_id",
        postgresql_where=text("submission_judgment_id IS NOT NULL"),
    ),
    Index(
        "ix_judge_dispatches_arena_judgment",
        "arena_judgment_id",
        postgresql_where=text("arena_judgment_id IS NOT NULL"),
    ),
    Index(
        "ix_judge_dispatches_solution_test_run",
        "solution_test_run_id",
        postgresql_where=text("solution_test_run_id IS NOT NULL"),
    ),
)


judge_case_attempts = Table(
    "judge_case_attempts",
    metadata,
    _id_column(),
    Column(
        "dispatch_id",
        String(36),
        ForeignKey("judge_dispatches.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("test_case_ordinal", Integer, nullable=False),
    Column(
        "attempt_number",
        Integer,
        nullable=False,
        comment="1, or 2 for the retry after an unclean validator exit or a recoverable sandbox failure.",
    ),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=False),
    Column("duration_ms", Integer, nullable=False, comment="Worker-observed time of the attempt."),
    Column("acquire_ms", Integer, nullable=True, comment="Container pair acquisition and artifact copy."),
    Column("setup_ms", Integer, nullable=True, comment="Run reset, isolate init, and process start."),
    Column("conversation_ms", Integer, nullable=True, comment="Bridge relay until both processes ended."),
    Column("finalize_ms", Integer, nullable=True, comment="Isolate metadata read and parse."),
    Column(
        "wall_time_ms",
        Integer,
        nullable=True,
        comment="Contestant wall time from isolate; the repetition total in standard mode.",
    ),
    Column("memory_kb", Integer, nullable=True),
    Column("output_bytes", Integer, nullable=True),
    Column(
        "repetitions_run", Integer, nullable=True, comment="Program runs the attempt performed; standard mode only."
    ),
    Column("verdict", SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]), nullable=True),
    Column(
        "crash_reason",
        SAEnum(CustomValidatorCrashReason, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    Column("failure_reason", String(32), nullable=True),
    Column("watchdog_stalled_side", String(16), nullable=True),
    Column("user_lines", Integer, nullable=True),
    Column("validator_lines", Integer, nullable=True),
    Column("user_bytes", Integer, nullable=True),
    Column("validator_bytes", Integer, nullable=True),
    UniqueConstraint(
        "dispatch_id",
        "test_case_ordinal",
        "attempt_number",
        name="uq_judge_case_attempts_case",
    ),
    CheckConstraint("attempt_number IN (1, 2)", name="ck_judge_case_attempts_attempt_number"),
    CheckConstraint("test_case_ordinal >= 1", name="ck_judge_case_attempts_ordinal"),
    CheckConstraint(
        "watchdog_stalled_side IS NULL OR watchdog_stalled_side IN ('contestant', 'validator')",
        name="ck_judge_case_attempts_stalled_side",
    ),
    CheckConstraint(
        _in_values("failure_reason", [member.value for member in CaseFailureReason], nullable=True),
        name="ck_judge_case_attempts_failure_reason",
    ),
    CheckConstraint(
        "duration_ms >= 0 AND user_lines >= 0 AND validator_lines >= 0"
        " AND user_bytes >= 0 AND validator_bytes >= 0 AND repetitions_run >= 0 AND output_bytes >= 0",
        name="ck_judge_case_attempts_non_negative",
    ),
)
