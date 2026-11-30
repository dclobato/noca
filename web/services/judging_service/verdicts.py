#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Verdict override flows."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.balloon_reconciliation import reconcile_problem_balloons
from shared.timing import compute_timestamp_seconds
from web.models import Contest, User, VerdictOverride
from web.models._base import _utcnow
from web.services.contest_event_service import contest_event_scope, record_contest_event
from web.services.judgment_utils import get_active_judgment

from .errors import JudgmentNotDoneError, SameVerdictError
from .permissions import can_override_verdict
from .rejudge import lock_submission_for_rejudge


async def override_verdict(
    session: AsyncSession,
    submission_id: str,
    new_verdict: Verdict,
    reason: str,
    actor: User,
    contest: Contest,
) -> VerdictOverride:
    """Persist a verdict override by the chief judge or a contest admin.

    The submission is locked with the same lock every rejudge takes, so an override
    and a rejudge of one submission serialize: an override cannot land on a judgment
    a concurrent rejudge has just superseded (#391). The override is recorded as a
    staff-only ``VERDICT_OVERRIDE`` contest event, linked from the override row and
    from the final-verdict transition it induces.
    """
    submission = await lock_submission_for_rejudge(session, submission_id, contest)
    if submission is None:
        raise HTTPException(status_code=404)
    if not can_override_verdict(actor, contest):
        raise HTTPException(status_code=403)

    active_judgment = get_active_judgment(submission)
    if active_judgment is None:
        raise HTTPException(status_code=404)
    if active_judgment.status != JudgmentStatus.DONE:
        raise JudgmentNotDoneError

    current_verdict = active_judgment.final_verdict
    if current_verdict is None:
        raise HTTPException(status_code=400, detail="The active judgment does not have a final verdict yet.")
    if new_verdict == current_verdict:
        raise SameVerdictError

    now = _utcnow()
    event = await record_contest_event(
        session,
        contest,
        ContestEventKind.VERDICT_OVERRIDE,
        actor=actor,
        staff={"original_verdict": current_verdict.value, "new_verdict": new_verdict.value},
        reason=reason,
        problem_id=submission.problem_id,
        submission_id=submission.id,
        team_id=submission.team_id,
        now=now,
    )
    override = VerdictOverride(
        judgment=active_judgment,
        submission=submission,
        overridden_by=actor.id,
        original_verdict=current_verdict,
        new_verdict=new_verdict,
        reason=reason,
        created_at=now,
        timestamp_seconds=compute_timestamp_seconds(contest.start_time, now),
        contest_event_id=event.id if event is not None else None,
    )
    session.add(override)
    with contest_event_scope(session, event):
        await session.flush()
    await reconcile_problem_balloons(
        session,
        submission.problem_id,
        cause_id=event.id if event else None,
        override_timestamp_seconds=submission.timestamp_seconds,
    )
    return override
