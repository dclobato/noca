#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Core table definitions for Arena submissions, judgments, test results, and user progress.

Tables defined here:
  - arena_submissions: one row per submission attempt
  - arena_submission_ai_reviews: AI review result for a submission (1:1, sparse)
  - arena_submission_teacher_feedback: teacher feedback on a submission (1:1, sparse)
  - arena_submission_judgments: one judgment per submission (autojudge only)
  - arena_submission_test_results: the stopping (first non-AC) case per judgment; an
    output-checker judgment also keeps a row for every executed AC case
  - arena_submission_output_checker_attempts: checker attempts of the last executed case
  - arena_problem_solvers: first still-Accepted submission per (user, problem) pair;
    source of truth for solved problems. Reconciled against the live verdicts on every
    terminal Arena judgment, so a rejudge that withdraws an AC removes the solver row
    and one that moves the first AC re-anchors solved_at. Badges are never taken back;
    this table is a statistic, not an honor (docs/ARENA_BADGES.md).
  - arena_problem_tried: problems a user has submitted to; updated on each new submission
"""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import Enum as SAEnum

from shared.enumerations import CustomValidatorCrashReason, Verdict

from .._base import _created_at_column, _id_column, _updated_at_column, metadata
from .._output_checker_attempt_table import (
    build_output_checker_attempt_table,
    internal_failure_check,
    internal_failure_column,
)

# Same type as ``arena_problems.artifact_generation``, whose value it records.
_test_data_generation_type = BigInteger().with_variant(Integer, "sqlite")

arena_submissions = Table(
    "arena_submissions",
    metadata,
    _id_column(),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    ),
    Column(
        "problem_id",
        String(36),
        ForeignKey("arena_problems.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    ),
    Column(
        "language_id",
        String(64),
        ForeignKey("languages.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Language key, e.g. 'gcc-c17'. String(64) matches languages.id definition.",
    ),
    Column("source_code", Text, nullable=False),
    Column(
        "source_hash",
        String(64),
        nullable=False,
        index=True,
        comment="SHA-256 hex digest of source_code. No uniqueness constraint: arena allows duplicate submits.",
    ),
    Column("source_size_bytes", Integer, nullable=False),
    Column(
        "problem_set_id",
        String(36),
        ForeignKey("arena_problem_sets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment=(
            "When set, the submission is tied to this problem set and visible to the "
            "set's teacher. NULL means the submission is private to the submitter."
        ),
    ),
    Column(
        "submit_to_ai",
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="When True, the submission should be forwarded to the configured AI provider for feedback",
    ),
    _created_at_column(),
    _updated_at_column(),
    Index("ix_arena_submissions_user_created_at", "user_id", "created_at"),
    Index("ix_arena_submissions_created_at_user_id", "created_at", "user_id"),
)

arena_submission_ai_reviews = Table(
    "arena_submission_ai_reviews",
    metadata,
    Column(
        "submission_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        primary_key=True,
        comment="1:1 FK to arena_submissions; submission_id is the primary key (at most one review per submission).",
    ),
    Column(
        "ai_response",
        Text,
        nullable=False,
        comment="AI provider response text for this submission",
    ),
    Column(
        "ai_response_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Timestamp when the AI provider response was stored",
    ),
    Column(
        "_ai_review_cost",
        Integer,
        nullable=True,
        default=None,
        comment="AI review cost stored as integer micros (value * 1_000_000); access via ai_review_cost property",
    ),
    Column(
        "used_platform_key",
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="True when the platform API key was used for this review; False when the user's own key was used",
    ),
)

arena_submission_teacher_feedback = Table(
    "arena_submission_teacher_feedback",
    metadata,
    Column(
        "submission_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        primary_key=True,
        comment="1:1 FK to arena_submissions; submission_id is the primary key (at most one feedback per submission).",
    ),
    Column(
        "teacher_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Teacher (ARENA_JUDGE/ARENA_ADMIN) who authored the feedback; SET NULL if that account is removed.",
    ),
    Column(
        "feedback_text",
        Text,
        nullable=False,
        comment="Free-text feedback the teacher left on the student's submission.",
    ),
    Column(
        "feedback_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Timestamp the feedback was last written (refreshed on every edit).",
    ),
)

arena_submission_judgments = Table(
    "arena_submission_judgments",
    metadata,
    _id_column(),
    Column(
        "submission_id",
        String(36),
        ForeignKey("arena_submissions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "status",
        String(20),
        nullable=False,
        comment="JudgmentStatus: QUEUED, DISPATCHED, JUDGING, DONE, FAILED, SUPERSEDED.",
    ),
    Column(
        "autojudge_verdict",
        String(10),
        nullable=True,
        comment="Verdict set by the autojudge worker.",
    ),
    Column(
        "final_verdict",
        String(10),
        nullable=True,
        comment="Equals autojudge_verdict; no human confirmation step in arena.",
    ),
    Column("compile_log", Text, nullable=True),
    Column("max_wall_time_ms", Integer, nullable=True),
    Column("max_memory_kb", Integer, nullable=True),
    Column(
        "max_output_bytes",
        Integer,
        nullable=True,
        comment="Peak stdout size in bytes produced by the solution across test cases.",
    ),
    Column("error_message", Text, nullable=True, comment="Internal judge error message."),
    Column("worker_id", String(200), nullable=True),
    Column(
        "attempt_token",
        String(72),
        nullable=True,
        comment=(
            "Attempt-scoped claim stamped at dispatch. Identifies one attempt at this run, "
            "not one worker: two attempts may share a worker_id (same host and process). "
            "Every later write of that attempt is fenced on it, so an attempt whose claim "
            "was taken over by a reaper requeue cannot mutate the run."
        ),
    ),
    Column(
        "operational_attempt_count",
        Integer,
        nullable=False,
        server_default=text("0"),
        comment="Durable number of Arena judge attempts claimed for infrastructure recovery.",
    ),
    Column(
        "last_operational_reason",
        String(32),
        nullable=True,
        comment="Low-cardinality reason for the latest infrastructure failure; never a traceback.",
    ),
    Column("retry_not_before", DateTime(timezone=True), nullable=True),
    Column("held_at", DateTime(timezone=True), nullable=True),
    Column(
        "hold_reason",
        String(32),
        nullable=True,
        comment="Machine-readable reason for an operator-recoverable hold.",
    ),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column(
        "test_data_generation",
        _test_data_generation_type,
        nullable=True,
        comment=(
            "arena_problems.artifact_generation of the test-case snapshot this judgment ran, "
            "stamped at dispatch; NULL until then. Judgments older than revision 202611250001 "
            "were backfilled with their problem's generation at the upgrade."
        ),
    ),
    _created_at_column(),
)

arena_submission_test_results = Table(
    "arena_submission_test_results",
    metadata,
    _id_column(),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("arena_submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "test_case_id",
        String(36),
        ForeignKey(
            "arena_test_cases.id",
            ondelete="SET NULL",
            name="arena_submission_test_results_test_case_id_fkey",
        ),
        nullable=True,
        index=True,
        comment="Nulled when the test case is deleted; the judgment's history survives.",
    ),
    Column(
        "test_case_ordinal",
        Integer,
        nullable=False,
        comment="1-based ordinal of the case in the snapshot the judgment ran; immutable.",
    ),
    Column(
        "verdict",
        String(10),
        nullable=True,
        comment="Verdict enum value for this test case; null only when internal_failure is set.",
    ),
    Column("wall_time_ms", Integer, nullable=True),
    Column("memory_kb", Integer, nullable=True),
    Column("exit_code", Integer, nullable=True),
    Column(
        "exit_signal",
        Integer,
        nullable=True,
        comment="Fatal signal number reported by isolate (exitsig), when the process was signal-killed.",
    ),
    Column("stdout_excerpt", Text, nullable=True),
    Column("stderr_excerpt", Text, nullable=True),
    internal_failure_column(),
    _created_at_column(),
    # A standard judgment stores only its stopping case and an interactive one none
    # (its history is its attempts); an output-checker judgment stores every
    # executed case (#381). A judgment runs
    # one snapshot, so its ordinals are unique; the case id may be NULL (#14).
    UniqueConstraint("judgment_id", "test_case_ordinal", name="uq_arena_submission_test_results_ordinal"),
    CheckConstraint("test_case_ordinal >= 1", name="ck_arena_submission_test_results_test_case_ordinal"),
    internal_failure_check("arena_submission_test_results"),
)

arena_submission_output_checker_attempts = build_output_checker_attempt_table(
    metadata,
    name="arena_submission_output_checker_attempts",
    owner_column="judgment_id",
    owner_table="arena_submission_judgments",
    prefix="arena_submission_output_checker",
)

arena_submission_interactive_attempts = Table(
    "arena_submission_interactive_attempts",
    metadata,
    _id_column(),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("arena_submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("attempt_number", Integer, nullable=False),
    Column(
        "test_case_ordinal",
        Integer,
        nullable=True,
        comment="1-based ordinal of the test case that parametrized this attempt; NULL for legacy rows.",
    ),
    Column("contestant_exit_code", Integer, nullable=True),
    Column("contestant_signal", Integer, nullable=True),
    Column("validator_exit_code", Integer, nullable=True),
    Column("validator_signal", Integer, nullable=True),
    Column(
        "transcript",
        JSON,
        nullable=True,
        comment="Ordered protocol conversation: {'lines': [{'dir', 'line', 'partial'?}], 'truncated': bool}.",
    ),
    Column("contestant_stderr_excerpt", Text, nullable=False, server_default=""),
    Column("validator_stderr_excerpt", Text, nullable=False, server_default=""),
    Column("wall_time_ms", Integer, nullable=True),
    Column("memory_kb", Integer, nullable=True),
    Column("output_bytes", Integer, nullable=True),
    Column("limit_outcome", String(16), nullable=True),
    Column("validator_verdict", SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]), nullable=True),
    Column(
        "crash_reason",
        SAEnum(CustomValidatorCrashReason, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    _created_at_column(),
    UniqueConstraint("judgment_id", "attempt_number", name="uq_arena_submission_interactive_attempt"),
    CheckConstraint("attempt_number IN (1, 2)", name="ck_arena_interactive_attempt_number"),
    CheckConstraint(
        "test_case_ordinal IS NULL OR test_case_ordinal >= 1",
        name="ck_arena_interactive_test_case_ordinal",
    ),
    CheckConstraint(
        "NOT (validator_verdict IS NOT NULL AND crash_reason IS NOT NULL)",
        name="ck_arena_interactive_outcome_exclusive",
    ),
    CheckConstraint(
        "limit_outcome IS NULL OR limit_outcome IN ('MLE', 'OLE', 'TLE')",
        name="ck_arena_limit_outcome",
    ),
    CheckConstraint(
        "validator_verdict IS NULL OR validator_verdict IN ('AC', 'WA', 'TLE', 'PE', 'RE')",
        name="ck_arena_validator_verdict",
    ),
)

arena_problem_solvers = Table(
    "arena_problem_solvers",
    metadata,
    Column(
        "problem_id",
        String(36),
        ForeignKey("arena_problems.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "solved_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Timestamp when the first AC judgment completed for this (user, problem) pair.",
    ),
)

arena_problem_tried = Table(
    "arena_problem_tried",
    metadata,
    Column(
        "problem_id",
        String(36),
        ForeignKey("arena_problems.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "user_id",
        String(36),
        ForeignKey("arena_users.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "last_tried_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Updated on each new submission. ON CONFLICT DO UPDATE at the service layer.",
    ),
)
