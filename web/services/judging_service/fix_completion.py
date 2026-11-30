#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Settle committed judging fixes from the current judgments of their members."""

import asyncio
import logging

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.db_schema import judging_fixes, pending_rejudges
from shared.services.balloon_reconciliation import reconcile_problem_balloons
from shared.services.problem_editor_save import lock_problem_row
from web.models import Contest, ContestEvent, Problem

from .rejudge_lifecycle import record_rejudge_completion
from .rejudge_settlement import settle_ordinary_rejudges, unsettled_member


async def active_judging_fix_generations(session: AsyncSession, contest_id: str) -> dict[str, int]:
    """Return the latest pending fix generation for each problem in a contest."""
    rows = await session.execute(
        select(judging_fixes.c.problem_id, func.max(judging_fixes.c.generation))
        .join(Problem, Problem.id == judging_fixes.c.problem_id)
        .where(Problem.contest_id == contest_id)
        .group_by(judging_fixes.c.problem_id)
    )
    return {problem_id: generation for problem_id, generation in rows}


async def settle_problem_fixes(session: AsyncSession, problem_id: str) -> bool:
    """Settle fully resolved fixes while serialized with edits, review and task creation."""
    if not await lock_problem_row(session, "contest", problem_id):
        return False
    problem = await session.get(Problem, problem_id, populate_existing=True)
    if problem is None:
        return False
    contest = await session.get(Contest, problem.contest_id)
    if contest is None:
        return False
    starts = (
        await session.scalars(
            select(ContestEvent)
            .join(judging_fixes, judging_fixes.c.event_id == ContestEvent.id)
            .where(judging_fixes.c.problem_id == problem.id)
            .order_by(ContestEvent.created_at, ContestEvent.id)
        )
    ).all()
    if not starts:
        return False
    event_ids = [start.id for start in starts]
    if await unsettled_member(session, problem, event_ids, strict=True):
        return False
    for start in starts:
        await record_rejudge_completion(session, contest, problem, start)
    await session.execute(delete(judging_fixes).where(judging_fixes.c.event_id.in_(event_ids)))
    await settle_ordinary_rejudges(session, problem.id, reconcile_balloons=False)
    await reconcile_problem_balloons(session, problem.id, cause_id=starts[-1].id)
    return True


async def run_judging_fix_reconciler(
    session_factory: async_sessionmaker[AsyncSession], stop_event: asyncio.Event, logger: logging.Logger
) -> None:
    """Look for committed work every few seconds and release locks after each problem."""
    while not stop_event.is_set():
        try:
            async with session_factory() as session:
                ids = (
                    await session.scalars(
                        select(judging_fixes.c.problem_id).union(select(pending_rejudges.c.problem_id))
                    )
                ).all()
        except Exception:
            logger.exception("Could not list pending judging fixes")
            ids = ()
        for problem_id in ids:
            if stop_event.is_set():
                break
            try:
                async with session_factory() as session:
                    if not await settle_problem_fixes(session, problem_id):
                        await settle_ordinary_rejudges(session, problem_id)
                    await session.commit()
            except Exception:
                logger.exception("Could not settle judging fixes for problem %s", problem_id)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5)
        except TimeoutError:
            continue
