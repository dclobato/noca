#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Resolve outstanding rejudge batches against the current judgments of their members."""

from collections.abc import Collection

from sqlalchemy import and_, delete, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import pending_rejudges
from shared.enumerations import JudgmentStatus
from shared.services.balloon_reconciliation import reconcile_problem_balloons
from shared.services.judgment_provenance import current_judgment_generation
from shared.services.problem_editor_save import lock_problem_row
from web.models import Contest, ContestEvent, Problem, Submission, SubmissionJudgment, SubmissionJudgmentAudit

from .rejudge_lifecycle import record_rejudge_completion


async def unsettled_member(
    session: AsyncSession, problem: Problem, event_ids: Collection[str], *, strict: bool
) -> bool:
    """Check whether any queued member still lacks a terminal current judgment."""
    members = (
        select(SubmissionJudgmentAudit.submission_id)
        .join(Submission, Submission.id == SubmissionJudgmentAudit.submission_id)
        .where(
            Submission.problem_id == problem.id,
            SubmissionJudgmentAudit.contest_event_id.in_(event_ids),
            SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED",
        )
        .distinct()
        .subquery()
    )
    stamped = SubmissionJudgment.test_data_generation
    current = literal(problem.artifact_generation)
    generation_mismatch = (
        stamped.is_distinct_from(current) if strict else not_(current_judgment_generation(stamped, current))
    )
    pending = await session.scalar(
        select(members.c.submission_id)
        .outerjoin(
            SubmissionJudgment,
            and_(
                SubmissionJudgment.submission_id == members.c.submission_id,
                SubmissionJudgment.status != JudgmentStatus.SUPERSEDED,
            ),
        )
        .where(
            or_(
                SubmissionJudgment.id.is_(None),
                and_(
                    SubmissionJudgment.status != JudgmentStatus.FAILED,
                    or_(
                        SubmissionJudgment.status != JudgmentStatus.DONE,
                        SubmissionJudgment.final_verdict.is_(None),
                        generation_mismatch,
                    ),
                ),
            )
        )
        .limit(1)
    )
    return pending is not None


async def settle_ordinary_rejudges(session: AsyncSession, problem_id: str, *, reconcile_balloons: bool = True) -> None:
    """Record completions and remove their pending rows under the problem lock."""
    if not await lock_problem_row(session, "contest", problem_id):
        return
    problem = await session.get(Problem, problem_id, populate_existing=True)
    if problem is None:
        return
    contest = await session.get(Contest, problem.contest_id)
    if contest is None:
        return
    starts = (
        await session.scalars(
            select(ContestEvent)
            .join(pending_rejudges, pending_rejudges.c.event_id == ContestEvent.id)
            .where(pending_rejudges.c.problem_id == problem_id)
            .order_by(ContestEvent.created_at, ContestEvent.id)
        )
    ).all()
    for start in starts:
        if await unsettled_member(session, problem, (start.id,), strict=False):
            continue
        await record_rejudge_completion(session, contest, problem, start)
        await session.execute(
            delete(pending_rejudges).where(
                pending_rejudges.c.problem_id == problem_id, pending_rejudges.c.event_id == start.id
            )
        )
        if reconcile_balloons:
            await reconcile_problem_balloons(session, problem.id, cause_id=start.id)
