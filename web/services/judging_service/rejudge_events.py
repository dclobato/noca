#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest-event helpers for rejudges and overrides (#391).

Every rejudge is public (owner decision on #391): the individual and recovery events
carry their free-text reason as staff text and never name the team publicly. A
rejudge that supersedes an overridden judgment also records the superseded override
as a staff consequence event.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.services.scoreboard_projection import ordinal_to_label
from web.models import Contest, ContestEvent, Problem, Submission, SubmissionJudgment, UberAdmin, User, VerdictOverride
from web.services.contest_event_service import PendingContestEvent, record_contest_event
from web.services.judgment_utils import get_current_judgment


def individual_rejudge_event(
    session: AsyncSession,
    contest: Contest,
    submission: Submission,
    actor: User | UberAdmin,
    reason: str,
) -> PendingContestEvent:
    """Build the pending ``REJUDGE`` event of one locked submission.

    Args:
        session: The request session.
        contest: The contest.
        submission: The submission, locked and with its judgments loaded.
        actor: The requester.
        reason: The normalized rejudge reason (staff text).

    Returns:
        A pending event, written only if the rejudge passes its checks.
    """
    current = get_current_judgment(submission)
    staff = {
        "from_status": current.status.value if current is not None else None,
        "from_verdict": current.final_verdict.value if current is not None and current.final_verdict else None,
        "recovery": current is not None and current.final_verdict is None,
    }
    return PendingContestEvent(
        session,
        contest,
        ContestEventKind.REJUDGE,
        actor=actor,
        public={"submission_count": 1},
        staff=staff,
        reason=reason,
        reason_category=ContestEventReasonCategory.OTHER,
        problem_id=submission.problem_id,
        submission_id=submission.id,
        team_id=submission.team_id,
    )


async def record_superseded_override(
    session: AsyncSession,
    contest: Contest,
    submission: Submission,
    superseded: SubmissionJudgment,
    cause: ContestEvent,
    actor: User | UberAdmin,
) -> ContestEvent | None:
    """Record that a rejudge superseded the newest override of ``superseded``, if it had one.

    Called under the submission lock, so no override can be added concurrently.

    Args:
        session: The request session.
        contest: The contest.
        submission: The rejudged submission.
        superseded: The judgment the rejudge just superseded.
        cause: The rejudge's primary event.
        actor: The rejudge requester.

    Returns:
        The consequence event, or ``None`` when the judgment had no override.
    """
    override = await session.scalar(
        select(VerdictOverride)
        .where(VerdictOverride.judgment_id == superseded.id)
        .order_by(VerdictOverride.created_at.desc(), VerdictOverride.id.desc())
        .limit(1)
    )
    if override is None:
        return None
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.OVERRIDE_SUPERSEDED,
        actor=actor,
        staff={
            "original_verdict": override.original_verdict.value,
            "new_verdict": override.new_verdict.value,
            "override_timestamp_seconds": override.timestamp_seconds,
        },
        problem_id=submission.problem_id,
        submission_id=submission.id,
        team_id=submission.team_id,
        caused_by=cause,
    )


def problem_snapshots(problems: list[Problem]) -> list[dict[str, str]]:
    """Return letter/title snapshots of ``problems`` in contest order, without duplicates.

    Args:
        problems: Problems, possibly repeated.

    Returns:
        One ``{"letter", "title"}`` snapshot per distinct problem, ordered by ordinal.
    """
    unique = {problem.id: problem for problem in problems}
    ordered = sorted(unique.values(), key=lambda problem: (problem.ordinal, problem.id))
    return [{"letter": ordinal_to_label(problem.ordinal), "title": problem.title} for problem in ordered]
