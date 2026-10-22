#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Backup keeps explanation source independently of its public visibility."""

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.web.test_contest_backup_service import _export, _restore, _seed_contest
from web.models.problem import Problem, ProblemTestCase
from web.models.users import UberAdmin


@pytest.mark.asyncio
async def test_backup_restores_rich_and_empty_explanations(
    session: AsyncSession, uberadmin: UberAdmin, tmp_path: Path
) -> None:
    """Local Markdown and None survive the existing backup format unchanged."""
    contest = await _seed_contest(session, uberadmin)
    problem = await session.scalar(select(Problem).where(Problem.contest_id == contest.id))
    assert problem is not None
    cases = (
        await session.scalars(
            select(ProblemTestCase).where(ProblemTestCase.problem_id == problem.id).order_by(ProblemTestCase.ordinal)
        )
    ).all()
    source = "**Solução** $x^2$\n\n::: align center\n\nWhy.\n\n```mermaid\ngraph TD; A-->B\n```"
    cases[0].explanation = source
    cases[1].explanation = None
    await session.commit()
    restored = await _restore(
        session, await _export(session, contest, tmp_path), uberadmin, slug="explanations", name="Explanations"
    )
    restored_problem = await session.scalar(select(Problem).where(Problem.contest_id == restored.id))
    assert restored_problem is not None
    restored_cases = (
        await session.scalars(
            select(ProblemTestCase)
            .where(ProblemTestCase.problem_id == restored_problem.id)
            .order_by(ProblemTestCase.ordinal)
        )
    ).all()
    assert [case.explanation for case in restored_cases] == [source, None]
