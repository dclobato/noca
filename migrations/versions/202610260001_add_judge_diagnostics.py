#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Add the diagnostics history of judgments, for both judge modes (#339, #347).

``judge_dispatches`` keeps one row per dispatch of a Contest judgment, an Arena
judgment, or a solution-test run, opened as soon as the dispatch claims its
owner; ``judge_case_attempts`` keeps lightweight metrics for every test-case
attempt of a dispatch. ``judge_mode`` tells interactive dispatches (bridge
counters and phases recorded) from standard ones (those columns stay NULL,
never zero). Existing judgments get no rows: they stay identifiable as history
recorded before this change, and nothing is reconstructed from
``max_wall_time_ms``.

This revision replaces ``202610250002``, which created the interactive-only
``interactive_dispatches``/``interactive_case_attempts`` and was never
released. A database stamped ``202610250002`` must be downgraded to
``202610250001`` with that revision's own file before upgrading here.

Write pattern: a dispatch gets one insert, at most one update when its case
loop starts, and one closing update; case attempts are insert-only. Both are
deleted only with their owner. Neither is pruned by a retention loop, so default
autovacuum remains suitable (about 1.5k Arena judgments and 30k case rows a
month at current volume).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "202610260001"
down_revision: str = "202610250001"
branch_labels: None = None
depends_on: None = None

_VERDICT_VALUES = ("AC", "PE", "WA", "TLE", "MLE", "OLE", "RE", "CE")
_CRASH_REASON_VALUES = ("SIGNAL", "STARTUP", "COMMUNICATION", "WATCHDOG")


def _verdict_enum_ref() -> postgresql.ENUM:
    return postgresql.ENUM(*_VERDICT_VALUES, name="verdict", create_type=False)


def _crash_reason_enum_ref() -> postgresql.ENUM:
    return postgresql.ENUM(*_CRASH_REASON_VALUES, name="customvalidatorcrashreason", create_type=False)


def upgrade() -> None:
    """Create the dispatch and case-attempt diagnostics tables."""
    op.create_table(
        "judge_dispatches",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("submission_judgment_id", sa.String(length=36), nullable=True),
        sa.Column("arena_judgment_id", sa.String(length=36), nullable=True),
        sa.Column("solution_test_run_id", sa.String(length=36), nullable=True),
        sa.Column("judge_mode", sa.String(length=16), nullable=False, comment="interactive or standard."),
        sa.Column("attempt_token", sa.String(length=72), nullable=False, comment="Claim stamped by this dispatch."),
        sa.Column("worker_id", sa.String(length=200), nullable=True),
        sa.Column("requeue_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "queued_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="When the job entered the queue for this dispatch; see queued_at_source.",
        ),
        sa.Column("queued_at_source", sa.String(length=16), nullable=False),
        sa.Column(
            "dispatched_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Owner started_at stamped at dispatch.",
        ),
        sa.Column(
            "cases_started_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the case loop started; NULL when the dispatch ended before any case.",
        ),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Observed end of this dispatch; NULL while running or when it died unobserved.",
        ),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("end_reason", sa.String(length=24), nullable=True),
        sa.CheckConstraint(
            "(CASE WHEN submission_judgment_id IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN arena_judgment_id IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN solution_test_run_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_judge_dispatches_single_owner",
        ),
        sa.CheckConstraint("judge_mode IN ('interactive', 'standard')", name="ck_judge_dispatches_judge_mode"),
        sa.CheckConstraint(
            "state IN ('active', 'completed', 'interrupted', 'abandoned')",
            name="ck_judge_dispatches_state",
        ),
        sa.CheckConstraint(
            "end_reason IS NULL OR end_reason IN "
            "('verdict', 'validator_failure', 'judge_failed', 'ownership_lost', 'error', 'superseded')",
            name="ck_judge_dispatches_end_reason",
        ),
        sa.CheckConstraint(
            "queued_at_source IN ('created', 'reaper_requeue')",
            name="ck_judge_dispatches_queued_at_source",
        ),
        sa.CheckConstraint("requeue_count >= 0", name="ck_judge_dispatches_requeue_count"),
        sa.ForeignKeyConstraint(["submission_judgment_id"], ["submission_judgments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["arena_judgment_id"], ["arena_submission_judgments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["solution_test_run_id"], ["solution_test_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("attempt_token", name="uq_judge_dispatches_attempt_token"),
    )
    op.create_index(
        "ix_judge_dispatches_submission_judgment",
        "judge_dispatches",
        ["submission_judgment_id"],
        postgresql_where=sa.text("submission_judgment_id IS NOT NULL"),
    )
    op.create_index(
        "ix_judge_dispatches_arena_judgment",
        "judge_dispatches",
        ["arena_judgment_id"],
        postgresql_where=sa.text("arena_judgment_id IS NOT NULL"),
    )
    op.create_index(
        "ix_judge_dispatches_solution_test_run",
        "judge_dispatches",
        ["solution_test_run_id"],
        postgresql_where=sa.text("solution_test_run_id IS NOT NULL"),
    )

    op.create_table(
        "judge_case_attempts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("dispatch_id", sa.String(length=36), nullable=False),
        sa.Column("test_case_ordinal", sa.Integer(), nullable=False),
        sa.Column(
            "attempt_number",
            sa.Integer(),
            nullable=False,
            comment="1, or 2 for the retry after an unclean validator exit or a recoverable sandbox failure.",
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, comment="Worker-observed time of the attempt."),
        sa.Column("acquire_ms", sa.Integer(), nullable=True, comment="Container pair acquisition and artifact copy."),
        sa.Column("setup_ms", sa.Integer(), nullable=True, comment="Run reset, isolate init, and process start."),
        sa.Column("conversation_ms", sa.Integer(), nullable=True, comment="Bridge relay until both processes ended."),
        sa.Column("finalize_ms", sa.Integer(), nullable=True, comment="Isolate metadata read and parse."),
        sa.Column(
            "wall_time_ms",
            sa.Integer(),
            nullable=True,
            comment="Contestant wall time from isolate; the repetition total in standard mode.",
        ),
        sa.Column("memory_kb", sa.Integer(), nullable=True),
        sa.Column("output_bytes", sa.Integer(), nullable=True),
        sa.Column(
            "repetitions_run",
            sa.Integer(),
            nullable=True,
            comment="Program runs the attempt performed; standard mode only.",
        ),
        sa.Column("verdict", _verdict_enum_ref(), nullable=True),
        sa.Column("crash_reason", _crash_reason_enum_ref(), nullable=True),
        sa.Column("failure_reason", sa.String(length=32), nullable=True),
        sa.Column("watchdog_stalled_side", sa.String(length=16), nullable=True),
        sa.Column("user_lines", sa.Integer(), nullable=True),
        sa.Column("validator_lines", sa.Integer(), nullable=True),
        sa.Column("user_bytes", sa.Integer(), nullable=True),
        sa.Column("validator_bytes", sa.Integer(), nullable=True),
        sa.CheckConstraint("attempt_number IN (1, 2)", name="ck_judge_case_attempts_attempt_number"),
        sa.CheckConstraint("test_case_ordinal >= 1", name="ck_judge_case_attempts_ordinal"),
        sa.CheckConstraint(
            "watchdog_stalled_side IS NULL OR watchdog_stalled_side IN ('contestant', 'validator')",
            name="ck_judge_case_attempts_stalled_side",
        ),
        sa.CheckConstraint(
            "failure_reason IS NULL OR failure_reason IN ('isolate_runtime', 'internal_error')",
            name="ck_judge_case_attempts_failure_reason",
        ),
        sa.CheckConstraint(
            "duration_ms >= 0 AND user_lines >= 0 AND validator_lines >= 0"
            " AND user_bytes >= 0 AND validator_bytes >= 0 AND repetitions_run >= 0 AND output_bytes >= 0",
            name="ck_judge_case_attempts_non_negative",
        ),
        sa.ForeignKeyConstraint(["dispatch_id"], ["judge_dispatches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "dispatch_id",
            "test_case_ordinal",
            "attempt_number",
            name="uq_judge_case_attempts_case",
        ),
    )


def downgrade() -> None:
    """Drop the diagnostics history; transcripts and verdicts are untouched."""
    op.drop_table("judge_case_attempts")
    op.drop_index("ix_judge_dispatches_solution_test_run", table_name="judge_dispatches")
    op.drop_index("ix_judge_dispatches_arena_judgment", table_name="judge_dispatches")
    op.drop_index("ix_judge_dispatches_submission_judgment", table_name="judge_dispatches")
    op.drop_table("judge_dispatches")
