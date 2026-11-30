#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rejudge and post-accept side effects."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.contest_events import ContestEventKind
from shared.enumerations import JudgmentStatus, RoleEnum
from shared.services.balloon_reconciliation import reconcile_problem_balloons
from shared.services.lock_service import LockClient, force_release_lock
from shared.timing import compute_timestamp_seconds
from web.models import (
    Contest,
    Problem,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
)
from web.models.contest import Task
from web.services.contest_event_service import PendingContestEvent
from web.services.judgment_utils import get_current_judgment, is_held_judgment

from .errors import NoFinalVerdictError, RejudgeNotEligibleError, StaleRejudgeOriginError
from .rejudge_events import individual_rejudge_event, record_superseded_override
from .rejudge_lifecycle import announce_started


async def lock_submission_for_rejudge(session: AsyncSession, submission_id: str, contest: Contest) -> Submission | None:
    """Lock a contest submission ``FOR UPDATE`` and reload its judgments under the lock.

    Every path that supersedes a judgment (individual and batch), and every verdict
    override (#391), takes this lock first, so concurrent requests for one submission
    run one after the other and the loser re-reads the state the winner committed. The
    judgments are
    reloaded with ``populate_existing`` because a collection loaded before the
    lock may already be stale.

    Args:
        session: Active database session.
        submission_id: Submission to lock.
        contest: Contest the submission must belong to.

    Returns:
        The locked submission with ``judgments`` (and their overrides) and ``problem`` loaded, or
        ``None`` when it does not exist in this contest.
    """
    # A submission's problem never changes, so it can be read before the lock.
    problem_id = await session.scalar(select(Submission.problem_id).where(Submission.id == submission_id))
    if problem_id is not None:
        await lock_problems_before_submissions(session, [problem_id])
    result = await session.execute(
        select(Submission)
        .join(Problem, Problem.id == Submission.problem_id)
        .where(Submission.id == submission_id, Problem.contest_id == contest.id)
        .options(
            selectinload(Submission.judgments).selectinload(SubmissionJudgment.overrides),
            selectinload(Submission.judgments).selectinload(SubmissionJudgment.confirmations),
            selectinload(Submission.problem),
        )
        .with_for_update(of=Submission)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def lock_problems_before_submissions(session: AsyncSession, problem_ids: Iterable[str]) -> None:
    """Take ``FOR KEY SHARE`` on the problems a judging action is about to touch, in id order.

    Lock order (#391): the problem first, then its submissions. A limit save holds
    its problem ``FOR UPDATE`` and then inserts batch rows that reference
    submissions; a rejudge or override holds a submission ``FOR UPDATE`` and then
    inserts a contest event that references the problem. Taking the problem's key
    share before the submission makes the judging action wait for an in-flight save
    instead of forming a lock cycle with it. ``FOR KEY SHARE`` does not block other
    judging actions or the autojudge's snapshot readers.

    Args:
        session: Active database session.
        problem_ids: Problems to lock.
    """
    ids = sorted(set(problem_ids))
    if ids:
        await session.execute(
            select(Problem.id)
            .where(Problem.id.in_(ids))
            .order_by(Problem.id)
            .with_for_update(read=True, key_share=True)
        )


async def release_review_locks(lock_client: LockClient | None, contest: Contest, judgment_ids: list[str]) -> None:
    """Drop the human-review locks of judgments that were just superseded.

    Args:
        lock_client: Valkey lock client, or ``None``/unavailable to skip.
        contest: Contest owning the judgments.
        judgment_ids: Superseded origin judgments.
    """
    if lock_client is None or not getattr(lock_client, "is_available", True):
        return
    for judgment_id in judgment_ids:
        await force_release_lock(lock_client, kind="review", contest_id=contest.id, resource_id=judgment_id)


def normalize_rejudge_reason(reason: str) -> str:
    """Normalize line endings and validate the 10 to 500 character justification.

    Raises:
        HTTPException: 400 when the stripped reason is outside the allowed length.
    """
    reason = reason.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not 10 <= len(reason) <= 500:
        raise HTTPException(status_code=400, detail="Rejudge reason must contain 10 to 500 characters.")
    return reason


async def queue_rejudge_for_loaded_submission(
    session: AsyncSession,
    submission: Submission,
    contest: Contest,
    lock_client: LockClient | None,
    *,
    actor: User | UberAdmin,
    reason: str,
    source_batch_id: str | None,
    expected_origin_id: str,
    recovery_batch_id: str | None = None,
    release_review_lock: bool = True,
    event: PendingContestEvent | None = None,
    judging_fix: bool = False,
) -> tuple[SubmissionJudgment, SubmissionJudgment]:
    """Supersede the current judgment and create a new queued judgment.

    The submission must have been locked with :func:`lock_submission_for_rejudge`
    in this transaction. Recoverable states are ``DONE`` with a final verdict
    (rejudge), ``FAILED`` without one (recovery of an internal failure), and a
    non-terminal judgment the judge gave up on (held after exhausting its attempts).

    A failure-recovery batch passes ``release_review_lock=False`` so no Valkey call
    happens while the batch holds database locks; it releases the locks after commit
    with :func:`release_review_locks`.

    ``event`` is the action's pending contest event (#391). It is ensured only after
    every eligibility check passes, so a refused item never creates it; the audit row
    links to it, and a superseded override is recorded as its consequence.

    Raises:
        HTTPException: 404 when the submission is outside the contest or has no
            current judgment.
        StaleRejudgeOriginError: ``expected_origin_id`` is no longer the current judgment.
        NoFinalVerdictError: The current judgment is ``DONE`` and awaits human confirmation.
        RejudgeNotEligibleError: The current judgment is queued or in progress.
    """
    if submission.problem.contest_id != contest.id:
        raise HTTPException(status_code=404)

    current_judgment = get_current_judgment(submission)
    if current_judgment is None:
        raise HTTPException(status_code=404)
    if current_judgment.id != expected_origin_id:
        raise StaleRejudgeOriginError
    if judging_fix:
        # Workers update the judgment without locking its submission. Lock and
        # refresh the authoritative origin before touching cases or its verdict.
        await session.refresh(current_judgment, with_for_update=True)
    elif current_judgment.status == JudgmentStatus.DONE:
        if current_judgment.final_verdict is None:
            raise NoFinalVerdictError
    elif not is_held_judgment(current_judgment) and (
        current_judgment.status != JudgmentStatus.FAILED or current_judgment.final_verdict is not None
    ):
        raise RejudgeNotEligibleError

    primary = await event.ensure() if event is not None else None
    if judging_fix and (primary is None or primary.kind != ContestEventKind.JUDGING_FIX_STARTED):
        raise ValueError("A judging-data fix requires its start event.")
    if release_review_lock:
        await release_review_locks(lock_client, contest, [current_judgment.id])

    previous_status = current_judgment.status
    previous_verdict = current_judgment.final_verdict
    current_judgment.status = JudgmentStatus.SUPERSEDED
    current_judgment.attempt_token = None
    now = datetime.now(UTC)
    new_judgment = SubmissionJudgment(
        submission=submission,
        id=str(uuid4()),
        submission_id=submission.id,
        status=JudgmentStatus.QUEUED,
        created_at=now,
        timestamp_seconds=compute_timestamp_seconds(contest.start_time, now),
    )
    session.add(new_judgment)
    session.add(
        SubmissionJudgmentAudit(
            judgment=new_judgment,
            submission_id=submission.id,
            actor_user_id=actor.id if isinstance(actor, User) else None,
            actor_uberadmin_id=actor.id if isinstance(actor, UberAdmin) else None,
            related_judgment_id=current_judgment.id,
            source_batch_id=source_batch_id,
            recovery_batch_id=recovery_batch_id,
            request_origin=(
                None
                if judging_fix
                else "failure_recovery_batch"
                if recovery_batch_id
                else "limit_change_batch"
                if source_batch_id
                else "individual"
            ),
            event_source="WEB",
            event_type="REJUDGE_REQUESTED",
            from_status=previous_status,
            to_status=JudgmentStatus.QUEUED,
            from_verdict=previous_verdict,
            to_verdict=None,
            message=reason,
            created_at=now,
            timestamp_seconds=new_judgment.timestamp_seconds,
            contest_event_id=primary.id if primary is not None else None,
        )
    )
    await session.flush()
    if primary is not None:
        await record_superseded_override(session, contest, submission, current_judgment, primary, actor)
    return current_judgment, new_judgment


async def rejudge_submission(
    session: AsyncSession,
    submission_id: str,
    actor: User | UberAdmin,
    contest: Contest,
    lock_client: LockClient | None = None,
    *,
    reason: str,
    expected_judgment_id: str,
) -> SubmissionJudgment:
    """Queue a rejudge (or recovery of a ``FAILED`` judgment) for one submission.

    Requested by the chief judge or a contest admin. ``expected_judgment_id`` is
    the judgment the requester was looking at: it is revalidated under the
    submission lock, so a stale page or a repeated request never supersedes a
    different judgment.
    """
    is_chief_judge = isinstance(actor, User) and actor.id == contest.chief_judge_id
    if not is_chief_judge and actor.role not in (RoleEnum.UBERADMIN, RoleEnum.ADMIN):
        raise HTTPException(status_code=403)

    reason = normalize_rejudge_reason(reason)
    if not expected_judgment_id:
        raise HTTPException(status_code=400, detail="The judgment to rejudge was not identified.")

    submission = await lock_submission_for_rejudge(session, submission_id, contest)
    if submission is None:
        raise HTTPException(status_code=404)

    async with individual_rejudge_event(session, contest, submission, actor, reason) as event:
        _, new_judgment = await queue_rejudge_for_loaded_submission(
            session,
            submission,
            contest,
            lock_client,
            actor=actor,
            reason=reason,
            source_batch_id=None,
            expected_origin_id=expected_judgment_id,
            event=event,
        )
        await announce_started(session, contest, event.event, (submission.problem,))
    return new_judgment


async def create_balloon_task_if_needed(session: AsyncSession, submission_id: str, contest: Contest) -> Task | None:
    """Reconcile a normal human-confirmed solve and return its new delivery, if any."""
    submission = await session.scalar(
        select(Submission).join(Problem).where(Submission.id == submission_id, Problem.contest_id == contest.id)
    )
    if submission is None:
        return None
    created = await reconcile_problem_balloons(session, submission.problem_id, submission_id=submission.id)
    task_id = created.get(submission.team_id)
    return await session.get(Task, task_id) if task_id is not None else None
