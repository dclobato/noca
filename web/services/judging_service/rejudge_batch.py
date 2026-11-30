#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rejudge of the submissions in a problem limit-change batch."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.enumerations import JudgmentStatus
from shared.services.lock_service import LockClient
from web.models import (
    Contest,
    Language,
    Problem,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchSubmission,
    Submission,
    SubmissionJudgment,
    UberAdmin,
    User,
)
from web.models._base import _utcnow
from web.services.contest_event_service import PendingContestEvent
from web.services.contest_service import ensure_contest_admin_or_uberadmin
from web.services.judgment_utils import get_current_judgment

from .rejudge import lock_problems_before_submissions, queue_rejudge_for_loaded_submission
from .rejudge_lifecycle import announce_started

_BATCH_REASON = "Rejudge requested from a problem limit-change batch."


async def queue_limit_change_batch_rejudges(
    session: AsyncSession,
    batch: ProblemLimitChangeBatch,
    contest: Contest,
    actor: User | UberAdmin,
    lock_client: LockClient | None,
    *,
    language_id: str | None = None,
) -> list[SubmissionJudgment]:
    """Queue rejudges for pending rows in a persisted problem-limit-change batch.

    The batch rows are re-read ``FOR UPDATE`` rather than trusted from the
    loaded relationship: two concurrent requests would otherwise both see the
    same rows as ``PENDING`` and both create a judgment for each. The lock
    serializes them, and the loser re-reads rows that are already ``QUEUED``.
    Each submission is then locked and its judgments reloaded, the lock the
    individual rejudge takes, so a batch and an individual request cannot both
    supersede the same judgment.
    """
    ensure_contest_admin_or_uberadmin(actor)
    if batch.contest_id != contest.id:
        raise HTTPException(status_code=404)

    # Problem before batch rows and submissions: the lock order a limit save uses (#391).
    await lock_problems_before_submissions(session, [batch.problem_id])
    locked_rows = (
        await session.execute(
            select(ProblemLimitChangeBatchSubmission)
            .where(ProblemLimitChangeBatchSubmission.batch_id == batch.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars()
    pending_rows = [
        row
        for row in locked_rows
        if row.rejudge_status == "PENDING" and (language_id is None or row.language_id == language_id)
    ]
    if not pending_rows:
        return []

    submission_ids = sorted({row.submission_id for row in pending_rows})
    # Submissions are locked in id order after the batch rows: the individual
    # path takes only one submission lock, so no lock cycle is possible.
    result = await session.execute(
        select(Submission)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(Submission.id.in_(submission_ids), Problem.contest_id == contest.id)
        .order_by(Submission.id)
        .options(selectinload(Submission.judgments), selectinload(Submission.problem))
        .with_for_update(of=Submission)
        .execution_options(populate_existing=True)
    )
    submissions = {submission.id: submission for submission in result.scalars().all()}

    now = _utcnow()
    new_judgments: list[SubmissionJudgment] = []
    # The display name is snapshotted, as the payload records labels rather than ids (#391).
    language_row = await session.get(Language, language_id) if language_id else None
    language = language_row.name if language_row is not None else (language_id or "all")
    async with PendingContestEvent(
        session,
        contest,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        actor=actor,
        public={"language": language, "queued_count": 0},
        staff={"batch_id": batch.id},
        reason=_BATCH_REASON,
        reason_category=ContestEventReasonCategory.LIMITS,
        problem_id=batch.problem_id,
    ) as event:
        for row in pending_rows:
            submission = submissions.get(row.submission_id)
            if submission is None:
                row.rejudge_status = "STALE"
                row.resolved_at = now
                continue

            active_judgment = get_current_judgment(submission)
            if (
                active_judgment is None
                or active_judgment.id != row.original_judgment_id
                or active_judgment.status != JudgmentStatus.DONE
                or active_judgment.final_verdict is None
                or active_judgment.final_verdict != row.original_final_verdict
            ):
                row.rejudge_status = "STALE"
                row.resolved_at = now
                continue

            _, new_judgment = await queue_rejudge_for_loaded_submission(
                session,
                submission,
                contest,
                lock_client,
                actor=actor,
                reason=_BATCH_REASON,
                source_batch_id=batch.id,
                expected_origin_id=row.original_judgment_id,
                event=event,
            )
            row.rejudge_status = "QUEUED"
            row.queued_judgment_id = new_judgment.id
            row.resolved_at = now
            new_judgments.append(new_judgment)

        # One event per request that queued something (#391); none when every row was stale.
        event.finalize(public={"language": language, "queued_count": len(new_judgments)}, staff={"batch_id": batch.id})
        if event.event is not None:
            problem = await session.get(Problem, batch.problem_id)
            if problem is None:
                raise RuntimeError("A queued rejudge requires its problem.")
            await announce_started(session, contest, event.event, (problem,))
        await session.flush()
    return new_judgments
