#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Queue the complete replacement generation while the problem is locked."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.db_schema import judging_fix_accepted_teams, judging_fixes
from shared.enumerations import TaskType
from web.models import Contest, Problem, Submission, UberAdmin, User
from web.models.contest import Task
from web.services.contest_event_service import PendingContestEvent
from web.services.first_solve_service import accepted_verdicts
from web.services.judgment_utils import get_current_judgment

from .rejudge import lock_submission_for_rejudge, queue_rejudge_for_loaded_submission
from .rejudge_lifecycle import announce_started, record_rejudge_completion


@dataclass(frozen=True, slots=True)
class QueuedFix:
    """Committed work to publish and review locks to release."""

    origins: tuple[str, ...]
    replacements: tuple[tuple[str, str], ...]


async def problem_submission_count(session: AsyncSession, problem_id: str) -> int:
    """Count submissions included in a fix, including every in-flight submission."""
    return int(
        await session.scalar(select(func.count()).select_from(Submission).where(Submission.problem_id == problem_id))
        or 0
    )


async def queue_problem_fix(
    session: AsyncSession,
    contest: Contest,
    problem: Problem,
    *,
    generation: int,
    actor: User | UberAdmin,
    reason_category: ContestEventReasonCategory,
    reason: str,
    confirmed_count: int,
    now: datetime,
) -> QueuedFix:
    """Create a started event and replace each active judgment under its normal locks.

    The caller holds the problem's exclusive lock, so new admissions cannot
    change membership. The caller commits together with the artifact change.
    """
    ids = (
        await session.scalars(select(Submission.id).where(Submission.problem_id == problem.id).order_by(Submission.id))
    ).all()
    if len(ids) != confirmed_count:
        raise ValueError("The confirmed submission count changed.")

    origins: list[str] = []
    replacements: list[tuple[str, str]] = []
    accepted = set(
        (
            await session.scalars(
                select(judging_fix_accepted_teams.c.team_id)
                .join(judging_fixes, judging_fixes.c.event_id == judging_fix_accepted_teams.c.event_id)
                .where(judging_fixes.c.problem_id == problem.id)
            )
        ).all()
    )
    # A delivery proves the team had an accepted result even if an earlier
    # individual rejudge has already superseded that judgment.
    accepted.update(
        await session.scalars(
            select(Task.team_id)
            .where(
                Task.problem_id == problem.id,
                Task.balloon_revoked.is_(False),
                Task.type.in_((TaskType.BALLOON, TaskType.FIRST_BALLOON)),
            )
            .distinct()
        )
    )
    async with PendingContestEvent(
        session,
        contest,
        ContestEventKind.JUDGING_FIX_STARTED,
        actor=actor,
        problem_id=problem.id,
        reason_category=reason_category,
        reason=reason,
        public={"submission_count": confirmed_count},
        now=now,
    ) as pending:
        event = await pending.ensure()
        if event is None:
            raise RuntimeError("A post-start fix must record a start event.")
        await announce_started(session, contest, event, (problem,))
        if not ids:
            await record_rejudge_completion(session, contest, problem, event, now=now)
            return QueuedFix((), ())
        for submission_id in ids:
            submission = await lock_submission_for_rejudge(session, submission_id, contest)
            if submission is None or (origin := get_current_judgment(submission)) is None:
                raise RuntimeError("A submission is missing its current judgment.")
            old, new = await queue_rejudge_for_loaded_submission(
                session,
                submission,
                contest,
                None,
                actor=actor,
                reason=reason,
                source_batch_id=None,
                expected_origin_id=origin.id,
                event=pending,
                judging_fix=True,
                release_review_lock=False,
            )
            if old.final_verdict in accepted_verdicts(accept_pe=contest.accept_pe):
                accepted.add(submission.team_id)
            origins.append(old.id)
            replacements.append((submission_id, new.id))
        await session.execute(
            insert(judging_fixes).values(
                event_id=event.id,
                problem_id=problem.id,
                generation=generation,
            )
        )
        if accepted:
            await session.execute(
                insert(judging_fix_accepted_teams),
                [{"event_id": event.id, "team_id": team_id} for team_id in sorted(accepted)],
            )
    return QueuedFix(tuple(origins), tuple(replacements))
