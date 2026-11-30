#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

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

from shared.enumerations import CustomValidatorCrashReason, JudgmentStatus, Verdict

from ._base import _created_at_column, _id_column, _updated_at_column, _utcnow, metadata
from ._output_checker_attempt_table import (
    build_output_checker_attempt_table,
    internal_failure_check,
    internal_failure_column,
)

submissions = Table(
    "submissions",
    metadata,
    _id_column(),
    Column(
        "problem_id",
        String(36),
        ForeignKey("problems.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Problem ID for this submission. RESTRICT on delete to prevent orphaned submissions.",
    ),
    Column(
        "team_id",
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="User ID of the team that made the submission. RESTRICT on delete to prevent orphaned submissions.",
    ),
    Column(
        "language_id",
        String(64),
        ForeignKey("languages.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="Language key from languages table, e.g. 'gcc-c17'.",
    ),
    Column("source_code", Text, nullable=False),
    Column(
        "source_hash",
        String(64),
        nullable=False,
        index=True,
        comment="SHA-256 hex digest of source_code for duplicate detection.",
    ),
    Column("source_size_bytes", Integer, nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=False,
        index=True,
        server_default="0",
        comment="Seconds since contest start when the submission was made. Used for ordering and tie-breaking.",
    ),
    _created_at_column(),
    _updated_at_column(),
    Index("ix_submissions_team_created_at", "team_id", "created_at"),
    UniqueConstraint("team_id", "problem_id", "language_id", "source_hash", name="uq_submission_dedup"),
)

submission_judgments = Table(
    "submission_judgments",
    metadata,
    _id_column(),
    Column("submission_id", String(36), ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False, index=True),
    Column(
        "status",
        SAEnum(JudgmentStatus, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=JudgmentStatus.QUEUED,
    ),
    Column(
        "autojudge_verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    Column(
        "final_verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    Column(
        "test_data_generation",
        BigInteger().with_variant(Integer, "sqlite"),
        nullable=True,
        comment="Artifact generation of the snapshot used by this judgment. NULL until stamped by its attempt.",
    ),
    Column("compile_log", Text, nullable=True),
    Column("max_wall_time_ms", Integer, nullable=True),
    Column("max_memory_kb", Integer, nullable=True),
    Column("min_wall_time_ms", Integer, nullable=True),
    Column("min_memory_kb", Integer, nullable=True),
    Column("error_message", Text, nullable=True),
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
        comment="Durable number of judge attempts claimed for infrastructure recovery.",
    ),
    Column(
        "last_operational_reason",
        String(32),
        nullable=True,
        comment="Low-cardinality reason for the latest infrastructure failure; never a traceback.",
    ),
    Column("retry_not_before", DateTime(timezone=True), nullable=True),
    Column("last_progress_at", DateTime(timezone=True), nullable=True),
    Column("held_at", DateTime(timezone=True), nullable=True),
    Column(
        "hold_reason",
        String(32),
        nullable=True,
        comment="Machine-readable reason for an operator-recoverable hold.",
    ),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=True,
        comment="Seconds since contest start when this judgment was created. Null for pre-migration rows.",
    ),
    Index(
        "ix_submission_judgments_recoverable",
        "status",
        "retry_not_before",
        postgresql_where=text("status IN ('QUEUED', 'DISPATCHED', 'JUDGING') AND held_at IS NULL"),
        sqlite_where=text("status IN ('QUEUED', 'DISPATCHED', 'JUDGING') AND held_at IS NULL"),
    ),
)

human_submission_confirmations = Table(
    "human_submission_confirmations",
    metadata,
    _id_column(),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("judge_id", String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True),
    Column(
        "confirmed_verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
    ),
    Column("is_chief_confirmation", Boolean, nullable=False, default=False),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=True,
        comment="Seconds since contest start when this confirmation was made. Null for pre-migration rows.",
    ),
    UniqueConstraint("judgment_id", "judge_id", name="uq_confirmation_judgment_judge"),
)

submission_test_results = Table(
    "submission_test_results",
    metadata,
    _id_column(),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("test_case_id", String(36), ForeignKey("test_cases.id", ondelete="SET NULL"), nullable=True, index=True),
    Column("test_case_ordinal", Integer, nullable=False),
    CheckConstraint("test_case_ordinal >= 1", name="ck_submission_test_results_test_case_ordinal"),
    Column(
        "verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
        comment="Null only when internal_failure is set: the output checker failed, not the contestant.",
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
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    UniqueConstraint("judgment_id", "test_case_ordinal", name="uq_submission_test_results_ordinal"),
    internal_failure_check("submission_test_results"),
)

submission_output_checker_attempts = build_output_checker_attempt_table(
    metadata,
    name="submission_output_checker_attempts",
    owner_column="judgment_id",
    owner_table="submission_judgments",
    prefix="submission_output_checker",
)

submission_interactive_attempts = Table(
    "submission_interactive_attempts",
    metadata,
    _id_column(),
    Column(
        "judgment_id", String(36), ForeignKey("submission_judgments.id", ondelete="CASCADE"), nullable=False, index=True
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
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    UniqueConstraint("judgment_id", "attempt_number", name="uq_submission_interactive_attempt"),
    CheckConstraint("attempt_number IN (1, 2)", name="ck_submission_interactive_attempt_number"),
    CheckConstraint(
        "test_case_ordinal IS NULL OR test_case_ordinal >= 1",
        name="ck_submission_interactive_test_case_ordinal",
    ),
    CheckConstraint(
        "NOT (validator_verdict IS NOT NULL AND crash_reason IS NOT NULL)",
        name="ck_submission_interactive_outcome_exclusive",
    ),
    CheckConstraint(
        "limit_outcome IS NULL OR limit_outcome IN ('MLE', 'OLE', 'TLE')",
        name="ck_submission_limit_outcome",
    ),
    CheckConstraint(
        "validator_verdict IS NULL OR validator_verdict IN ('AC', 'WA', 'TLE', 'PE', 'RE')",
        name="ck_submission_validator_verdict",
    ),
)

submission_judgment_audit = Table(
    "submission_judgment_audit",
    metadata,
    _id_column(),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "submission_id",
        String(36),
        ForeignKey("submissions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("actor_user_id", String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column(
        "actor_uberadmin_id", String(36), ForeignKey("uber_admins.id", ondelete="SET NULL"), nullable=True, index=True
    ),
    Column(
        "related_judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    ),
    Column(
        "source_batch_id",
        String(36),
        ForeignKey("problem_limit_change_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    ),
    Column(
        "recovery_batch_id",
        String(36),
        ForeignKey("judgment_recovery_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    ),
    # Origin survives deletion of the optional batch references.
    Column("request_origin", String(24), nullable=True),
    CheckConstraint("actor_user_id IS NULL OR actor_uberadmin_id IS NULL", name="ck_judgment_audit_actor_exclusive"),
    CheckConstraint(
        "request_origin IS NULL OR request_origin IN ('individual', 'limit_change_batch', 'failure_recovery_batch')",
        name="ck_judgment_audit_origin",
    ),
    Column("event_source", String(20), nullable=False),
    Column("event_type", String(40), nullable=False),
    Column(
        "from_status",
        SAEnum(JudgmentStatus, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    Column(
        "to_status",
        SAEnum(JudgmentStatus, values_callable=lambda e: [m.value for m in e]),
        nullable=True,
    ),
    Column("from_verdict", SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]), nullable=True),
    Column("to_verdict", SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]), nullable=True),
    Column("message", String(500), nullable=True),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=True,
        comment="Seconds since contest start when this audit event occurred. Null for pre-migration rows.",
    ),
    Column(
        "contest_event_id",
        String(36),
        ForeignKey("contest_events.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Contest event that caused this audit row (#391); null for ordinary judging transitions.",
    ),
)

verdict_overrides = Table(
    "verdict_overrides",
    metadata,
    _id_column(),
    Column("submission_id", String(36), ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False, index=True),
    Column(
        "judgment_id",
        String(36),
        ForeignKey("submission_judgments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "overridden_by",
        String(36),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    ),
    Column(
        "original_verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
    ),
    Column(
        "new_verdict",
        SAEnum(Verdict, values_callable=lambda e: [m.value for m in e]),
        nullable=False,
    ),
    Column("reason", String(1000), nullable=False),
    Column(
        "timestamp_seconds",
        Integer,
        nullable=True,
        comment="Seconds since contest start when this override was applied. Null for pre-migration rows.",
    ),
    _created_at_column(),
    _updated_at_column(),
    Column(
        "contest_event_id",
        String(36),
        ForeignKey("contest_events.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Contest event this override recorded (#391). Null for pre-migration rows.",
    ),
)
