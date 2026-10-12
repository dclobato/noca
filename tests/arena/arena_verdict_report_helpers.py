#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared fixtures and assertions for class-report verdict tests."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_arena_problem_set_service import NOW

from arena.models.arena_classes import ArenaClass
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmissionJudgment
from arena.models.arena_users import ArenaUser
from arena.services import arena_class_full_report_service as full
from arena.services import arena_problem_set_service as svc
from arena.services.arena_class_verdict_report_service import VERDICT_COLUMNS, VerdictBlock
from shared.db_schema.arena import (
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
)
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_problem_set_snapshots import snapshot_problem_set


async def _make_set(
    session: AsyncSession,
    teacher: ArenaUser,
    arena_class: ArenaClass,
    *,
    name: str,
    deadline: datetime,
    problems: list[ArenaProblem],
) -> str:
    """Create a closed problem set with an explicit deadline, bypassing the scheduler."""
    problem_set = ArenaProblemSet(class_id=arena_class.id, name=name, starts_on=None, deadline=deadline)
    session.add(problem_set)
    await session.flush()
    if problems:
        await svc.add_problems_to_set(
            session,
            actor_id=teacher.id,
            actor_role=teacher.role,
            set_id=problem_set.id,
            refs=[problem.id for problem in problems],
        )
    return problem_set.id


async def _frozen_set(
    session: AsyncSession,
    teacher: ArenaUser,
    arena_class: ArenaClass,
    *,
    name: str,
    deadline: datetime,
    problems: list[ArenaProblem],
) -> str:
    """Create a closed set and freeze it the way the rating worker would."""
    set_id = await _make_set(session, teacher, arena_class, name=name, deadline=deadline, problems=problems)
    await snapshot_problem_set(session, set_id=set_id, now=deadline)
    return set_id


async def _drop_membership_history(session: AsyncSession, set_id: str, *, deadline: datetime) -> None:
    """Leave the set stamped as frozen but without the history the snapshot wrote."""
    await session.execute(
        arena_problem_sets.update()
        .where(arena_problem_sets.c.id == set_id)
        .values(membership_frozen_at=deadline, verdict_counts_frozen_at=None)
    )
    await session.execute(
        arena_problem_set_verdict_count_snapshots.delete().where(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id
        )
    )
    await session.flush()


async def _drop_counts_marker(session: AsyncSession, set_id: str) -> None:
    """Leave a frozen set whose counts could never be rebuilt faithfully."""
    await session.execute(
        arena_problem_sets.update().where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=None)
    )
    await session.flush()


async def _rejudge(session: AsyncSession, submission_id: str, verdict: Verdict) -> None:
    """Retire a submission's judgment and replace it, as the judge does."""
    current = await session.scalar(
        select(ArenaSubmissionJudgment).where(ArenaSubmissionJudgment.submission_id == submission_id)
    )
    assert current is not None
    current.status = JudgmentStatus.SUPERSEDED.value
    session.add(
        ArenaSubmissionJudgment(
            id=str(uuid.uuid4()),
            submission_id=submission_id,
            status=JudgmentStatus.DONE.value,
            final_verdict=verdict.value,
        )
    )
    await session.flush()


async def _build(
    session: AsyncSession, teacher: ArenaUser, arena_class: ArenaClass, *, now: datetime = NOW
) -> full.ClassFullReport:
    return await full.build_class_full_report(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        now=now,
    )


def _as_counts(cell: VerdictBlock | None) -> dict[str, int]:
    """Read one slice as ``{"judged": n}`` plus every verdict that occurred."""
    assert cell is not None
    counts = {"judged": cell.judged}
    accepted = cell.judged - sum(cell.counts)
    if accepted:
        counts[Verdict.AC.value] = accepted
    counts.update({verdict.value: count for verdict, count in zip(VERDICT_COLUMNS, cell.counts, strict=True) if count})
    return counts


def _counts(report: full.ClassFullReport, student: int = 0) -> list[dict[str, int]]:
    """Read every set block of one student row as plain count dictionaries."""
    return [_as_counts(cell) for cell in report.students[student].verdicts.cells]


def _row_of(report: full.ClassFullReport, user_id: str) -> full.FullReportStudentRow:
    """Return the report row of one student, whoever sorts first."""
    return next(row for row in report.students if row.user_id == user_id)
