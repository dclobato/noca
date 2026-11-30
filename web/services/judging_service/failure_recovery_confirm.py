#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Confirm a failure-recovery batch: revalidate every origin under lock and replace it in one transaction."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from web.models import (
    Contest,
    JudgmentRecoveryBatch,
    JudgmentRecoveryBatchItem,
    Problem,
    Submission,
    SubmissionJudgment,
    UberAdmin,
    User,
)
from web.services.contest_event_service import PendingContestEvent
from web.services.judging_service.errors import (
    NoFinalVerdictError,
    RejudgeNotEligibleError,
    StaleRejudgeOriginError,
)
from web.services.judging_service.failure_recovery_prepare import (
    ensure_can_recover,
    is_batch_author,
)
from web.services.judging_service.failure_selection import condition_of
from web.services.judging_service.rejudge import (
    lock_problems_before_submissions,
    normalize_rejudge_reason,
    queue_rejudge_for_loaded_submission,
)
from web.services.judging_service.rejudge_events import problem_snapshots
from web.services.judging_service.rejudge_lifecycle import announce_started
from web.services.judgment_utils import get_current_judgment

SKIP_MISSING = "missing"
SKIP_ALREADY_RECOVERED = "already_recovered"
SKIP_NO_LONGER_ELIGIBLE = "no_longer_eligible"
SKIP_CONDITION_CHANGED = "condition_changed"


@dataclass
class RecoveryOutcome:
    """What a confirmation did, for the caller's post-commit publication.

    ``successors`` and ``origin_ids`` are empty when the batch had already been
    confirmed: the persisted result is returned and nothing is published again.
    """

    batch: JudgmentRecoveryBatch
    already_completed: bool = False
    successors: list[SubmissionJudgment] = field(default_factory=list)
    origin_ids: list[str] = field(default_factory=list)


async def _lock_submissions(session: AsyncSession, contest: Contest, ids: list[str]) -> dict[str, Submission]:
    """Lock the batch's submissions ``FOR UPDATE`` in id order and reload their judgments.

    The individual rejudge locks one submission and the limit-change batch locks
    submissions in the same order, so no lock cycle is possible.
    """
    result = await session.execute(
        select(Submission)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(Submission.id.in_(ids), Problem.contest_id == contest.id)
        .order_by(Submission.id)
        .options(selectinload(Submission.judgments), selectinload(Submission.problem))
        .with_for_update(of=Submission)
        .execution_options(populate_existing=True)
    )
    return {submission.id: submission for submission in result.scalars().all()}


def _skip(item: JudgmentRecoveryBatchItem, reason: str) -> None:
    item.result = "SKIPPED"
    item.skip_reason = reason


async def confirm_recovery_batch(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    batch_id: str,
    *,
    reason: str,
) -> RecoveryOutcome:
    """Recover every still-eligible origin of a prepared batch, atomically.

    The batch row is locked first, which serializes repeated confirmations; a
    completed batch returns its persisted result. The submissions are then locked in
    id order and each origin is re-read under the lock. Confirmation never prunes previews, so a
    concurrent prune cannot race it (a locked batch is skipped by the prune). An origin that is no longer the
    current judgment, or no longer in the observed condition, is skipped with a reason.
    An unexpected error propagates so the caller rolls back everything: the batch stays
    ``PREPARED``. No Valkey or queue call happens here.

    Args:
        session: Active database session; the caller commits, then publishes the jobs.
        contest: Contest from the authenticated route context.
        actor: Requester; must be the batch's author and still hold permission.
        batch_id: Batch to confirm.
        reason: Justification, 10 to 500 characters as for an individual rejudge.

    Raises:
        HTTPException: 403 (permission or not the author), 404 (unknown/expired batch),
            400 (invalid justification).
    """
    ensure_can_recover(actor, contest)
    batch = await session.scalar(
        select(JudgmentRecoveryBatch)
        .where(JudgmentRecoveryBatch.id == batch_id, JudgmentRecoveryBatch.contest_id == contest.id)
        .options(selectinload(JudgmentRecoveryBatch.items))
        .with_for_update(of=JudgmentRecoveryBatch)
        .execution_options(populate_existing=True)
    )
    if batch is None:
        raise HTTPException(status_code=404)
    if not is_batch_author(batch, actor):
        raise HTTPException(status_code=403)
    if batch.status == "COMPLETED":
        return RecoveryOutcome(batch=batch, already_completed=True)
    reason = normalize_rejudge_reason(reason)

    items = sorted(batch.items, key=lambda item: item.submission_id)
    # Problems before submissions, the lock order a limit save uses (#391).
    item_problems = await session.scalars(
        select(Submission.problem_id).where(Submission.id.in_([item.submission_id for item in items]))
    )
    await lock_problems_before_submissions(session, item_problems.all())
    submissions = await _lock_submissions(session, contest, [item.submission_id for item in items])
    outcome = RecoveryOutcome(batch=batch)
    recovered_problems: list[Problem] = []
    async with _recovery_event(session, contest, actor, batch.id, reason) as event:
        for item in items:
            submission = submissions.get(item.submission_id)
            current = get_current_judgment(submission) if submission is not None else None
            if submission is None:
                _skip(item, SKIP_MISSING)
            elif current is None or current.id != item.origin_judgment_id:
                _skip(item, SKIP_ALREADY_RECOVERED)
            elif (condition := condition_of(current)) is None:
                _skip(item, SKIP_NO_LONGER_ELIGIBLE)
            elif condition != item.observed_condition:
                _skip(item, SKIP_CONDITION_CHANGED)
            else:
                try:
                    origin, successor = await queue_rejudge_for_loaded_submission(
                        session,
                        submission,
                        contest,
                        None,
                        actor=actor,
                        reason=reason,
                        source_batch_id=None,
                        expected_origin_id=item.origin_judgment_id,
                        recovery_batch_id=batch.id,
                        release_review_lock=False,
                        event=event,
                    )
                except StaleRejudgeOriginError, RejudgeNotEligibleError, NoFinalVerdictError:
                    _skip(item, SKIP_NO_LONGER_ELIGIBLE)
                    continue
                item.result = "RECOVERED"
                item.successor_judgment_id = successor.id
                outcome.successors.append(successor)
                outcome.origin_ids.append(origin.id)
                recovered_problems.append(submission.problem)

        batch.status = "COMPLETED"
        batch.reason = reason
        batch.completed_at = datetime.now(UTC)
        batch.recovered_count = len(outcome.successors)
        batch.skipped_count = len(items) - len(outcome.successors)
        problem_ids = sorted({problem.id for problem in recovered_problems})
        event.finalize(
            public={"problems": problem_snapshots(recovered_problems), "recovered_count": batch.recovered_count},
            staff={"batch_id": batch.id, "problem_ids": problem_ids, "skipped_count": batch.skipped_count},
            problem_id=problem_ids[0] if len(problem_ids) == 1 else None,
        )
        await announce_started(session, contest, event.event, recovered_problems)
        await session.flush()
    return outcome


def _recovery_event(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, batch_id: str, reason: str
) -> PendingContestEvent:
    """The batch's pending public event, written only once an origin is actually recovered (#391)."""
    return PendingContestEvent(
        session,
        contest,
        ContestEventKind.REJUDGE_RECOVERY_BATCH,
        actor=actor,
        public={"problems": [], "recovered_count": 0},
        staff={"batch_id": batch_id},
        reason=reason,
        reason_category=ContestEventReasonCategory.OTHER,
    )
