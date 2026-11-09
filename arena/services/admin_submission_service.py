#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Admin-facing service for browsing all Arena submissions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.services.pagination_service import Pagination, clamp_page
from arena.services.submission_list_service import build_arena_submission_query
from shared.enumerations import JudgmentStatus
from shared.queue_schema import ArenaSubmissionJob
from shared.services.arena_account_lifecycle import lock_arena_submission
from shared.services.judge_diagnostics_model import NOT_AVAILABLE_REQUEUES, ReaperRequeueSummary
from shared.services.judge_diagnostics_view import load_reaper_requeue_counts


@dataclass(frozen=True)
class AdminSubmissionListRow:
    """One row shown in the admin submission list.

    Attributes:
        submission_id: UUID of the arena submission.
        user_id: UUID of the submitting Arena user.
        user_name: Display name of the submitting user.
        problem_number: Public sequential problem number.
        problem_title: Problem display title.
        language_id: Language key (e.g. 'python3').
        language_name: Language display name.
        submitted_at: Timestamp of the submission.
        verdict: ``final_verdict`` from the active judgment, or ``None`` when pending.
        status: ``JudgmentStatus`` string of the active judgment, or ``None``.
        submit_to_ai: ``True`` when the submission was queued for AI review.
        has_ai_review: ``True`` when a completed AI review row exists.
        avatar_revision: Cache-busting revision of the user's effective avatar,
            appended as ``?v=`` to the avatar URL so a list page hits the browser cache.
        judgment_id: The active judgment's id, or ``None`` when the submission has none.
        reaper_requeues: Reaper requeue count of the active judgment (#348).
    """

    submission_id: str
    user_id: str
    user_name: str
    problem_number: int
    problem_title: str
    language_id: str
    language_name: str
    submitted_at: datetime
    verdict: str | None
    status: str | None
    submit_to_ai: bool
    has_ai_review: bool
    avatar_revision: int
    judgment_id: str | None = None
    reaper_requeues: ReaperRequeueSummary = NOT_AVAILABLE_REQUEUES


_ALLOWED_PER_PAGE: set[int] = {10, 25, 50, 100, 500}
_DEFAULT_PER_PAGE = 25


async def list_submissions_paginated(
    session: AsyncSession,
    *,
    page: int,
    per_page: int,
    search: str = "",
    verdict_filter: str | None = None,
    status_filter: str | None = None,
    ai_filter: str | None = None,
    language_filter: str | None = None,
    problem_filter: str | None = None,
    sort_dir: str = "desc",
    date_from_utc: datetime | None = None,
    date_to_utc: datetime | None = None,
) -> Pagination[AdminSubmissionListRow]:
    """Return a paginated list of all Arena submissions with optional filters.

    Delegates to ``build_arena_submission_query`` with ``include_user=True`` so
    user columns appear at indices 14 (nome) and 15 (user id), and with
    ``include_judgment_id=True`` so one aggregate query loads the page's reaper
    requeue counts (#348).

    Args:
        session: Active async database session.
        page: Requested page number, starting at one.
        per_page: Number of records per page.
        search: ilike match against ``arena_users.nome`` or ``email_normalizado``.
        verdict_filter: Exact ``final_verdict`` value (e.g. ``"WA"``).
        status_filter: Exact active ``JudgmentStatus`` value (e.g. ``"FAILED"``).
        ai_filter: ``"yes"`` → ``submit_to_ai=True``; ``"no"`` → ``False``; else all.
        language_filter: Exact ``language_id`` match.
        problem_filter: Exact match on cast(arena_number). ``"10"`` matches only
            problem 10, not 100 or 210.
        sort_dir: ``"asc"`` for oldest first; any other value gives newest first.
        date_from_utc: Inclusive UTC lower bound for the submission timestamp.
        date_to_utc: Exclusive UTC upper bound for the submission timestamp.

    Returns:
        Pagination[AdminSubmissionListRow]: Paginated submission rows in ``sort_dir`` order.
    """
    base = build_arena_submission_query(
        user_search=search or None,
        verdict_filter=verdict_filter or None,
        status_filter=status_filter or None,
        ai_filter=ai_filter or None,
        language_filter=language_filter or None,
        problem_filter=problem_filter or None,
        date_from_utc=date_from_utc,
        date_to_utc=date_to_utc,
        sort_dir=sort_dir,
        include_user=True,
        include_judgment_id=True,
    )

    count_stmt = select(func.count()).select_from(base.order_by(None).subquery())
    total: int = await session.scalar(count_stmt) or 0

    effective_page = clamp_page(page, total=total, per_page=per_page)
    rows = (await session.execute(base.limit(per_page).offset((effective_page - 1) * per_page))).all()
    requeues = await load_reaper_requeue_counts(
        session,
        domain="arena",
        judgments={row.active_judgment_id: row[9] for row in rows if row.active_judgment_id is not None},
    )

    items = [
        AdminSubmissionListRow(
            submission_id=row[0],
            user_id=row[15],
            user_name=row[14],
            problem_number=row[2],
            problem_title=row[3],
            language_id=row[4],
            language_name=row[5],
            submitted_at=row[7],
            verdict=row[8],
            status=row[9],
            submit_to_ai=row[11],
            has_ai_review=row[12] is not None,
            avatar_revision=row[16],
            judgment_id=row.active_judgment_id,
            reaper_requeues=requeues.get(row.active_judgment_id, NOT_AVAILABLE_REQUEUES)
            if row.active_judgment_id is not None
            else NOT_AVAILABLE_REQUEUES,
        )
        for row in rows
    ]
    return Pagination(items=items, page=effective_page, per_page=per_page, total=total)


async def reenqueue_failed_submission(session: AsyncSession, *, submission_id: str) -> ArenaSubmissionJob | None:
    """Reset a FAILED submission's latest judgment to QUEUED and build its job.

    Only submissions whose most recent judgment is in the terminal ``FAILED``
    state can be re-enqueued — that state is an internal judge error that
    produced no verdict, so resetting the existing judgment row in place (rather
    than superseding it) is safe and leaves no orphan judgments.

    The caller owns the transaction: commit the returned reset, then enqueue the
    job. Returns ``None`` (leaving the session unchanged) when the submission is
    missing or its latest judgment is not ``FAILED``.

    Args:
        session: Active async database session.
        submission_id: UUID of the arena submission to re-enqueue.

    Returns:
        The ready-to-enqueue ``ArenaSubmissionJob``, or ``None`` when the
        submission cannot be re-enqueued.
    """
    submission = await session.get(ArenaSubmission, submission_id)
    if submission is None:
        return None

    # Locked so an overlapping second request waits for this one and then finds
    # the judgment already QUEUED instead of enqueueing the same job twice.
    judgment = (
        await session.execute(
            select(ArenaSubmissionJudgment)
            .where(ArenaSubmissionJudgment.submission_id == submission_id)
            .order_by(ArenaSubmissionJudgment.created_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if judgment is None or judgment.status != JudgmentStatus.FAILED.value:
        return None

    judgment.status = JudgmentStatus.QUEUED.value
    judgment.autojudge_verdict = None
    judgment.final_verdict = None
    judgment.compile_log = None
    judgment.error_message = None
    judgment.worker_id = None
    judgment.attempt_token = None
    judgment.operational_attempt_count = 0
    judgment.last_operational_reason = None
    judgment.retry_not_before = None
    judgment.held_at = None
    judgment.hold_reason = None
    judgment.started_at = None
    judgment.finished_at = None
    judgment.max_wall_time_ms = None
    judgment.max_memory_kb = None
    await session.flush()

    return ArenaSubmissionJob(
        judgment_id=judgment.id,
        submission_id=submission.id,
        user_id=submission.user_id,
        problem_id=submission.problem_id,
        language_id=submission.language_id,
        requeue_count=0,
    )


class ArenaRejudgeInFlightError(Exception):
    """The submission's active judgment is still queued or being judged.

    Raised by :func:`force_rejudge_arena_submission` before it changes anything.
    """


#: Active statuses that refuse a force rejudge unless the judgment is held.
_IN_FLIGHT_STATUSES = frozenset(
    {JudgmentStatus.QUEUED.value, JudgmentStatus.DISPATCHED.value, JudgmentStatus.JUDGING.value}
)


async def force_rejudge_arena_submission(session: AsyncSession, *, submission_id: str) -> ArenaSubmissionJob | None:
    """Supersede a submission's active judgment and queue a fresh one.

    Unlike :func:`reenqueue_failed_submission` (which only recovers the terminal
    ``FAILED`` internal-error state by resetting the row in place), this admin
    action forces a brand-new judgment — notably for a ``DONE`` submission that
    already produced a verdict. The active (most recent non-superseded)
    judgment is marked ``SUPERSEDED`` and a new ``QUEUED`` judgment is inserted,
    preserving the previous judgment's history. The Arena detail page shows the
    most recent non-superseded judgment, so the new queued judgment becomes the
    displayed one.

    Eligibility (#372). A ``QUEUED``, ``DISPATCHED`` or ``JUDGING`` judgment is
    refused, as Contest refuses it: superseding a running attempt orphans its
    work and, since that attempt still holds the claim, lets its writes land on
    a superseded row. A held judgment (the judge gave up on it) stays eligible,
    as in Contest, and the supersede clears its ``attempt_token`` and
    ``worker_id``: one hold path keeps the failing attempt's token, and a claim
    left on a superseded row would still authorize that attempt's case writes.
    ``DONE`` and ``FAILED`` rows keep their token, because the diagnostics view
    marks the owner's current dispatch by it. The bulk ``rejudge-all`` is
    stricter and skips held judgments too.

    Concurrency. The submission is locked in the Arena lifecycle order and the
    active judgment is read ``FOR UPDATE``, so an overlapping force rejudge,
    failed-judgment re-enqueue or held-judgment resume finishes first and this
    call then sees its result — a replacement ``QUEUED`` judgment is refused.

    The caller owns the transaction: commit the returned change, then enqueue the
    job. Returns ``None`` (leaving the session unchanged) when the submission is
    missing or has no non-superseded judgment to supersede.

    Args:
        session: Active async database session.
        submission_id: UUID of the arena submission to rejudge.

    Returns:
        The ready-to-enqueue ``ArenaSubmissionJob``, or ``None`` when the
        submission cannot be rejudged.

    Raises:
        ArenaRejudgeInFlightError: The active judgment is queued or being judged
            and not held.
    """
    submission = await session.get(ArenaSubmission, submission_id)
    if submission is None or not await lock_arena_submission(session, submission_id):
        return None

    active_judgment = (
        await session.execute(
            select(ArenaSubmissionJudgment)
            .where(
                ArenaSubmissionJudgment.submission_id == submission_id,
                ArenaSubmissionJudgment.status != JudgmentStatus.SUPERSEDED.value,
            )
            .order_by(ArenaSubmissionJudgment.created_at.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if active_judgment is None:
        return None
    in_flight = active_judgment.status in _IN_FLIGHT_STATUSES
    if in_flight and active_judgment.held_at is None:
        raise ArenaRejudgeInFlightError(f"Arena submission {submission_id} is still being judged")

    active_judgment.status = JudgmentStatus.SUPERSEDED.value
    if in_flight:
        active_judgment.attempt_token = None
        active_judgment.worker_id = None
    new_judgment = ArenaSubmissionJudgment(
        id=str(uuid.uuid4()),
        submission_id=submission.id,
        status=JudgmentStatus.QUEUED.value,
    )
    session.add(new_judgment)
    await session.flush()

    return ArenaSubmissionJob(
        judgment_id=new_judgment.id,
        submission_id=submission.id,
        user_id=submission.user_id,
        problem_id=submission.problem_id,
        language_id=submission.language_id,
        requeue_count=0,
    )
