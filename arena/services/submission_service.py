#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena submission creation and autojudge enqueue service."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.services.arena_problem_set_language_service import load_language_policy
from arena.services.arena_problem_set_service import _is_accepting, _is_active_member
from arena.services.problem_access_service import accepts_free_practice
from arena.services.rate_limit_service import check_submission_rate_limit
from shared.db_schema import languages as _language
from shared.db_schema.arena import arena_problem_custom_validators as _arena_problem_custom_validator
from shared.db_schema.arena import arena_problem_ratings as _arena_problem_rating
from shared.db_schema.arena import arena_problem_set_problems as _arena_problem_set_problems
from shared.db_schema.arena import arena_problem_tried as _arena_problem_tried
from shared.db_schema.arena import arena_problems as _arena_problem
from shared.db_schema.arena import arena_test_cases as _arena_test_case
from shared.enumerations import CustomValidatorActiveState, JudgmentStatus, ProblemValidatorType
from shared.queue_schema import ArenaSubmissionJob
from shared.services.arena_account_lifecycle import lock_arena_user
from shared.services.arena_query_helpers import is_excluded_from_problem_rating
from shared.services.problem_judgeability import ProblemJudgeabilityFacts, judgeability_error


class ArenaSubmissionServiceError(ValueError):
    """Raised when an Arena submission cannot be accepted."""


class ArenaSubmissionRateLimitError(ArenaSubmissionServiceError):
    """Raised when the user has exceeded the per-window submission rate limit.

    Attributes:
        next_allowed_at: Earliest moment the window will have a free slot.
    """

    def __init__(self, next_allowed_at: datetime) -> None:
        """Initialise with the next-allowed timestamp."""
        super().__init__("Submission rate limit reached.")
        self.next_allowed_at = next_allowed_at


@dataclass(frozen=True)
class ArenaSubmissionCreationResult:
    """Submission and judgment rows created by the Arena submission service.

    Attributes:
        submission: The created ``ArenaSubmission`` ORM row.
        judgment: The created ``ArenaSubmissionJudgment`` ORM row.
        job: The ready-to-enqueue autojudge job.
        rate_limit_exceeded: True when the user was over the rate limit but the
            submission was created anyway because ``bypass_rate_limit`` was set
            (staff). False for regular within-limit submissions.
        rate_limit_next_allowed_at: When ``rate_limit_exceeded`` is True, the
            earliest moment the window would have had a free slot; otherwise None.
    """

    submission: ArenaSubmission
    judgment: ArenaSubmissionJudgment
    job: ArenaSubmissionJob
    rate_limit_exceeded: bool = False
    rate_limit_next_allowed_at: datetime | None = None


async def create_arena_submission(
    *,
    session: AsyncSession,
    user_id: str,
    problem_id: str,
    language_id: str,
    source_code: str,
    problem_set_id: str | None = None,
    bypass_rate_limit: bool = False,
    rate_limit_window_minutes: int = 5,
    rate_limit_max_submissions: int = 10,
) -> ArenaSubmissionCreationResult:
    """Create an Arena submission and update progress counters.

    The caller owns the database transaction and must commit before enqueueing
    the returned job, so the worker never picks up a job whose rows are not yet
    visible in the database. Aggregate rating attempt counters count
    ``ARENA_USER`` submissions only; staff submissions still create tried rows.

    Args:
        session: Active async database session (caller commits).
        user_id: Arena user UUID.
        problem_id: Arena problem UUID.
        language_id: Language key for compilation/execution.
        source_code: Raw source code string.
        problem_set_id: When set, ties the submission to a problem set (making it
            visible to the set's teacher). The set must currently accept submissions,
            contain the problem, and accept the language, and the user must be an
            active member of its class.
            None (the default) keeps the submission private.
        bypass_rate_limit: When True, skip the per-user rate limit check (e.g. admins/judges).
        rate_limit_window_minutes: Rolling window length for the rate limit check.
        rate_limit_max_submissions: Maximum submissions allowed in the window.

    Returns:
        ArenaSubmissionCreationResult with the ORM rows and the ready-to-enqueue job.

    Raises:
        ArenaSubmissionRateLimitError: When the user exceeds the submission rate limit.
        ArenaSubmissionServiceError: When validation fails (empty code, unknown problem,
            an invalid problem set tie, or a language the set does not accept).
    """
    allowed, next_allowed_at = await check_submission_rate_limit(
        session, user_id, rate_limit_window_minutes, rate_limit_max_submissions
    )
    rate_limit_exceeded = not allowed
    if not allowed and not bypass_rate_limit:
        raise ArenaSubmissionRateLimitError(next_allowed_at)  # type: ignore[arg-type]

    source_bytes = source_code.encode("utf-8")
    if not source_bytes:
        raise ArenaSubmissionServiceError("Source code cannot be empty.")
    # NUL bytes are valid UTF-8 but cannot be stored in PostgreSQL text columns,
    # and never appear in legitimate source code.
    if "\x00" in source_code:
        raise ArenaSubmissionServiceError("Source code must be a text source file.")

    now = datetime.now(UTC)
    problem_state = (
        (
            await session.execute(
                select(_arena_problem.c.enabled, _arena_problem.c.retired_at)
                .where(_arena_problem.c.id == problem_id)
                .with_for_update()
            )
        )
        .mappings()
        .one_or_none()
    )
    if problem_state is None:
        raise ArenaSubmissionServiceError("Problem does not exist.")
    if await lock_arena_user(session, user_id) is None:
        raise ArenaSubmissionServiceError("Your account no longer exists.")
    if problem_set_id is None and not accepts_free_practice(
        enabled=problem_state["enabled"], retired_at=problem_state["retired_at"]
    ):
        raise ArenaSubmissionServiceError("This problem only accepts submissions through an existing assignment.")
    if problem_set_id is not None:
        await _validate_problem_set_tie(session, user_id, problem_id, problem_set_id)
        await _validate_problem_set_language(session, problem_set_id, language_id)
    await _validate_problem_language_and_cases(session, problem_id, language_id)
    first_attempt = await _is_first_attempt(session, user_id, problem_id)
    is_rating_participant = await _counts_as_rating_attempt(session, user_id, problem_id)
    await _ensure_rating_row(session, problem_id)

    submission = ArenaSubmission(
        id=str(uuid.uuid4()),
        user_id=user_id,
        problem_id=problem_id,
        language_id=language_id,
        source_code=source_code,
        source_hash=hashlib.sha256(source_bytes).hexdigest(),
        source_size_bytes=len(source_bytes),
        problem_set_id=problem_set_id,
    )
    session.add(submission)

    judgment = ArenaSubmissionJudgment(
        id=str(uuid.uuid4()),
        submission_id=submission.id,
        status=JudgmentStatus.QUEUED.value,
    )
    session.add(judgment)

    await _mark_tried(session, user_id, problem_id, now)
    await _increment_submission_stats(
        session,
        problem_id,
        first_attempt=first_attempt,
        count_rating_attempt=is_rating_participant,
    )
    await session.flush()

    job = ArenaSubmissionJob(
        judgment_id=judgment.id,
        submission_id=submission.id,
        user_id=user_id,
        problem_id=problem_id,
        language_id=language_id,
        requeue_count=0,
    )
    return ArenaSubmissionCreationResult(
        submission=submission,
        judgment=judgment,
        job=job,
        rate_limit_exceeded=rate_limit_exceeded,
        rate_limit_next_allowed_at=next_allowed_at if rate_limit_exceeded else None,
    )


async def _validate_problem_language_and_cases(session: AsyncSession, problem_id: str, language_id: str) -> None:
    problem_exists = await session.scalar(select(_arena_problem.c.id).where(_arena_problem.c.id == problem_id))
    if problem_exists is None:
        raise ArenaSubmissionServiceError("Arena problem not found.")

    language_exists = await session.scalar(
        select(_language.c.id).where(
            _language.c.id == language_id,
            _language.c.active.is_(True),
        )
    )
    if language_exists is None:
        raise ArenaSubmissionServiceError("Language is not available.")

    # One shared contract, decided from the problem's stored strategy: an
    # interactive problem needs an active valid validator and secret input-only
    # cases; a standard one needs cases that all carry an expected output.
    strategy = await session.scalar(select(_arena_problem.c.validator_type).where(_arena_problem.c.id == problem_id))
    active_state = await session.scalar(
        select(_arena_problem_custom_validator.c.active_state).where(
            _arena_problem_custom_validator.c.problem_id == problem_id
        )
    )
    counts = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(_arena_test_case.c.is_sample.is_(False)),
                func.count().filter(_arena_test_case.c.output_size_bytes.is_(None)),
            ).where(_arena_test_case.c.problem_id == problem_id)
        )
    ).one()
    reason = judgeability_error(
        ProblemJudgeabilityFacts(
            strategy=strategy or ProblemValidatorType.STANDARD,
            total_case_count=int(counts[0]),
            secret_case_count=int(counts[1]),
            cases_missing_expected_output=int(counts[2]),
            has_active_valid_validator=active_state == CustomValidatorActiveState.VALID,
        )
    )
    if reason is not None:
        raise ArenaSubmissionServiceError(reason)


async def _validate_problem_set_tie(
    session: AsyncSession,
    user_id: str,
    problem_id: str,
    problem_set_id: str,
) -> None:
    """Validate that the user may tie this submission to the given problem set.

    The set must currently accept submissions (``starts_on <= now <= deadline``),
    contain the problem, and the user must be an active member of the set's class.

    The set row lock is the closure barrier. The snapshot writer freezes a set
    under that same lock, so acceptance is decided only after it is held: the
    row is re-read, a frozen set is refused whatever its dates say, and the
    clock is read again rather than trusted from before the wait. A tied
    submission therefore either commits before the freeze, and is part of the
    snapshot and of the similarity analysis, or is refused. Without this a
    request that began before the deadline and waited on a lock could add a
    submission to a closure that was already recorded.

    Raises:
        ArenaSubmissionServiceError: When any of those conditions does not hold.
    """
    problem_set = await session.scalar(
        select(ArenaProblemSet)
        .where(ArenaProblemSet.id == problem_set_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if problem_set is None:
        raise ArenaSubmissionServiceError("Problem set not found.")
    if problem_set.membership_frozen_at is not None or not _is_accepting(problem_set, datetime.now(UTC)):
        raise ArenaSubmissionServiceError("This problem set is not accepting submissions.")
    in_set = await session.scalar(
        select(_arena_problem_set_problems.c.problem_id).where(
            _arena_problem_set_problems.c.problem_set_id == problem_set_id,
            _arena_problem_set_problems.c.problem_id == problem_id,
        )
    )
    if in_set is None:
        raise ArenaSubmissionServiceError("This problem is not part of the problem set.")
    if not await _is_active_member(session, class_id=problem_set.class_id, user_id=user_id):
        raise ArenaSubmissionServiceError("You are not registered in this problem set's class.")


async def _validate_problem_set_language(session: AsyncSession, problem_set_id: str, language_id: str) -> None:
    """Refuse a tied submission in a language the set does not accept.

    Runs after :func:`_validate_problem_set_tie`, so the set row lock is held and a
    concurrent policy edit (which takes the same lock) is either fully visible or
    not at all. Staff rate-limit exemptions do not apply here.

    Raises:
        ArenaSubmissionServiceError: When the set's policy excludes the language.
    """
    policy = await load_language_policy(session, problem_set_id)
    if not policy.allows(language_id):
        raise ArenaSubmissionServiceError("This language is not allowed in this problem set.")


async def _is_first_attempt(session: AsyncSession, user_id: str, problem_id: str) -> bool:
    existing = await session.scalar(
        select(_arena_problem_tried.c.problem_id).where(
            _arena_problem_tried.c.user_id == user_id,
            _arena_problem_tried.c.problem_id == problem_id,
        )
    )
    return existing is None


async def _counts_as_rating_attempt(session: AsyncSession, user_id: str, problem_id: str) -> bool:
    """Return whether this user's attempt should count toward the rating row.

    Mirrors the rating recompute rule: the problem owner's own submissions are
    excluded, and user roles do not affect whether attempts count.

    Args:
        session: Active async database session.
        user_id: The submitting user's id.
        problem_id: The problem being attempted.

    Returns:
        bool: True when the attempt should increment ``attempted_users``.
    """
    owner_id = await session.scalar(select(_arena_problem.c.owner_id).where(_arena_problem.c.id == problem_id))
    return not is_excluded_from_problem_rating(user_id, owner_id)


async def _ensure_rating_row(session: AsyncSession, problem_id: str) -> None:
    existing = await session.scalar(
        select(_arena_problem_rating.c.problem_id).where(_arena_problem_rating.c.problem_id == problem_id)
    )
    if existing is not None:
        return
    await session.execute(_arena_problem_rating.insert().values(problem_id=problem_id))


async def _mark_tried(session: AsyncSession, user_id: str, problem_id: str, tried_at: datetime) -> None:
    from sqlalchemy.engine import CursorResult

    result: CursorResult[Any] = await session.execute(  # type: ignore[assignment]
        update(_arena_problem_tried)
        .where(
            _arena_problem_tried.c.user_id == user_id,
            _arena_problem_tried.c.problem_id == problem_id,
        )
        .values(last_tried_at=tried_at)
    )
    if result.rowcount:
        return
    await session.execute(
        _arena_problem_tried.insert().values(
            user_id=user_id,
            problem_id=problem_id,
            last_tried_at=tried_at,
        )
    )


async def _increment_submission_stats(
    session: AsyncSession,
    problem_id: str,
    *,
    first_attempt: bool,
    count_rating_attempt: bool,
) -> None:
    values: dict[str, Any] = {
        "total_submissions": _arena_problem_rating.c.total_submissions + 1,
    }
    if first_attempt and count_rating_attempt:
        values["attempted_users"] = _arena_problem_rating.c.attempted_users + 1
    await session.execute(
        update(_arena_problem_rating).where(_arena_problem_rating.c.problem_id == problem_id).values(**values)
    )
