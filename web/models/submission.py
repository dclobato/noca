#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Mapped, relationship

from shared.db_schema import human_submission_confirmations as human_submission_confirmations_table
from shared.db_schema import submission_interactive_attempts as submission_interactive_attempts_table
from shared.db_schema import submission_judgment_audit as submission_judgment_audit_table
from shared.db_schema import submission_judgments as submission_judgments_table
from shared.db_schema import submission_test_results as submission_test_results_table
from shared.db_schema import submissions as submissions_table
from shared.db_schema import verdict_overrides as verdict_overrides_table
from shared.enumerations import CustomValidatorCrashReason, JudgmentStatus, Verdict
from web.database import Base

if TYPE_CHECKING:
    from web.models.language import Language
    from web.models.output_checker_attempt import SubmissionOutputCheckerAttempt
    from web.models.problem import Problem, ProblemTestCase
    from web.models.users import User


class Submission(Base):
    __table__ = submissions_table

    id: Mapped[str]
    problem_id: Mapped[str]
    team_id: Mapped[str]
    language_id: Mapped[str]
    source_code: Mapped[str]
    source_hash: Mapped[str]
    source_size_bytes: Mapped[int]
    timestamp_seconds: Mapped[int]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]

    problem: Mapped[Problem] = relationship("Problem", foreign_keys=[submissions_table.c.problem_id])
    team: Mapped[User] = relationship("User", foreign_keys=[submissions_table.c.team_id], back_populates="submissions")
    language: Mapped[Language] = relationship("Language", foreign_keys=[submissions_table.c.language_id])
    judgments: Mapped[list[SubmissionJudgment]] = relationship(
        "SubmissionJudgment",
        back_populates="submission",
    )
    overrides: Mapped[list[VerdictOverride]] = relationship(
        "VerdictOverride",
        back_populates="submission",
    )


class SubmissionJudgment(Base):
    __table__ = submission_judgments_table

    id: Mapped[str]
    submission_id: Mapped[str]
    status: Mapped[JudgmentStatus]
    autojudge_verdict: Mapped[Verdict | None]
    final_verdict: Mapped[Verdict | None]
    test_data_generation: Mapped[int | None]
    compile_log: Mapped[str | None]
    max_wall_time_ms: Mapped[int | None]
    max_memory_kb: Mapped[int | None]
    min_wall_time_ms: Mapped[int | None]
    min_memory_kb: Mapped[int | None]
    error_message: Mapped[str | None]
    worker_id: Mapped[str | None]
    attempt_token: Mapped[str | None]
    operational_attempt_count: Mapped[int]
    last_operational_reason: Mapped[str | None]
    retry_not_before: Mapped[datetime | None]
    last_progress_at: Mapped[datetime | None]
    held_at: Mapped[datetime | None]
    hold_reason: Mapped[str | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime]
    timestamp_seconds: Mapped[int | None]

    submission: Mapped[Submission] = relationship("Submission", back_populates="judgments")
    test_results: Mapped[list[SubmissionTestResult]] = relationship(
        "SubmissionTestResult",
        back_populates="judgment",
    )
    interactive_attempts: Mapped[list[SubmissionInteractiveAttempt]] = relationship(
        "SubmissionInteractiveAttempt",
        back_populates="judgment",
        cascade="all, delete-orphan",
        order_by="SubmissionInteractiveAttempt.attempt_number",
    )
    output_checker_attempts: Mapped[list[SubmissionOutputCheckerAttempt]] = relationship(
        "SubmissionOutputCheckerAttempt",
        back_populates="judgment",
        cascade="all, delete-orphan",
        order_by="SubmissionOutputCheckerAttempt.attempt_number",
    )
    confirmations: Mapped[list[HumanSubmissionConfirmation]] = relationship(
        "HumanSubmissionConfirmation",
        foreign_keys="HumanSubmissionConfirmation.judgment_id",
        back_populates="judgment",
    )
    audit_logs: Mapped[list[SubmissionJudgmentAudit]] = relationship(
        "SubmissionJudgmentAudit",
        primaryjoin="SubmissionJudgment.id == foreign(SubmissionJudgmentAudit.judgment_id)",
        back_populates="judgment",
    )
    overrides: Mapped[list[VerdictOverride]] = relationship(
        "VerdictOverride",
        back_populates="judgment",
    )


class HumanSubmissionConfirmation(Base):
    __table__ = human_submission_confirmations_table

    id: Mapped[str]
    judgment_id: Mapped[str]
    judge_id: Mapped[str]
    confirmed_verdict: Mapped[Verdict]
    is_chief_confirmation: Mapped[bool]
    created_at: Mapped[datetime]
    timestamp_seconds: Mapped[int | None]

    judgment: Mapped[SubmissionJudgment] = relationship(
        "SubmissionJudgment",
        foreign_keys=[human_submission_confirmations_table.c.judgment_id],
        back_populates="confirmations",
    )
    judge: Mapped[User] = relationship(
        "User",
        foreign_keys=[human_submission_confirmations_table.c.judge_id],
        back_populates="confirmations_as_judge",
    )


class SubmissionTestResult(Base):
    __table__ = submission_test_results_table

    id: Mapped[str]
    judgment_id: Mapped[str]
    test_case_id: Mapped[str | None]
    test_case_ordinal: Mapped[int]
    verdict: Mapped[Verdict | None]
    wall_time_ms: Mapped[int | None]
    memory_kb: Mapped[int | None]
    exit_code: Mapped[int | None]
    exit_signal: Mapped[int | None]
    stdout_excerpt: Mapped[str | None]
    stderr_excerpt: Mapped[str | None]
    internal_failure: Mapped[bool]
    created_at: Mapped[datetime]

    judgment: Mapped[SubmissionJudgment] = relationship(
        "SubmissionJudgment",
        back_populates="test_results",
    )
    test_case: Mapped[ProblemTestCase | None] = relationship("ProblemTestCase")


class SubmissionInteractiveAttempt(Base):
    """Bounded diagnostics for one Contest interactive attempt."""

    __table__ = submission_interactive_attempts_table

    id: Mapped[str]
    judgment_id: Mapped[str]
    attempt_number: Mapped[int]
    contestant_exit_code: Mapped[int | None]
    contestant_signal: Mapped[int | None]
    validator_exit_code: Mapped[int | None]
    validator_signal: Mapped[int | None]
    transcript: Mapped[dict[str, Any] | None]
    contestant_stderr_excerpt: Mapped[str]
    validator_stderr_excerpt: Mapped[str]
    wall_time_ms: Mapped[int | None]
    memory_kb: Mapped[int | None]
    output_bytes: Mapped[int | None]
    limit_outcome: Mapped[str | None]
    validator_verdict: Mapped[Verdict | None]
    crash_reason: Mapped[CustomValidatorCrashReason | None]
    created_at: Mapped[datetime]

    judgment: Mapped[SubmissionJudgment] = relationship(
        "SubmissionJudgment",
        back_populates="interactive_attempts",
    )


class SubmissionJudgmentAudit(Base):
    __table__ = submission_judgment_audit_table

    id: Mapped[str]
    judgment_id: Mapped[str]
    submission_id: Mapped[str]
    actor_user_id: Mapped[str | None]
    actor_uberadmin_id: Mapped[str | None]
    related_judgment_id: Mapped[str | None]
    source_batch_id: Mapped[str | None]
    recovery_batch_id: Mapped[str | None]
    request_origin: Mapped[str | None]
    event_source: Mapped[str]
    event_type: Mapped[str]
    from_status: Mapped[JudgmentStatus | None]
    to_status: Mapped[JudgmentStatus | None]
    from_verdict: Mapped[Verdict | None]
    to_verdict: Mapped[Verdict | None]
    message: Mapped[str | None]
    created_at: Mapped[datetime]
    timestamp_seconds: Mapped[int | None]
    contest_event_id: Mapped[str | None]

    judgment: Mapped[SubmissionJudgment] = relationship(
        "SubmissionJudgment",
        primaryjoin="foreign(SubmissionJudgmentAudit.judgment_id) == SubmissionJudgment.id",
        back_populates="audit_logs",
    )


class VerdictOverride(Base):
    __table__ = verdict_overrides_table

    id: Mapped[str]
    submission_id: Mapped[str]
    judgment_id: Mapped[str]
    overridden_by: Mapped[str]
    original_verdict: Mapped[Verdict]
    new_verdict: Mapped[Verdict]
    reason: Mapped[str]
    timestamp_seconds: Mapped[int | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    contest_event_id: Mapped[str | None]

    submission: Mapped[Submission] = relationship("Submission", back_populates="overrides")
    judgment: Mapped[SubmissionJudgment] = relationship("SubmissionJudgment", back_populates="overrides")
    chief_judge: Mapped[User] = relationship("User", foreign_keys=[verdict_overrides_table.c.overridden_by])
