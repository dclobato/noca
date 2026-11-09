#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest and solution-test worker writes never revive a terminal row (#372).

No current route makes a claimed Contest judgment or solution-test run terminal,
so these fences are defense in depth. Each row keeps the very token the call
passes: a different token would already fail the claim term, and the test would
not exercise the status term.
"""

from __future__ import annotations

import uuid

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _make_judgment, _make_language, _make_submission
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from autojudge.db import open_db
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import solution_test_runs, submission_judgments
from shared.enumerations import JudgmentStatus, Verdict
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import User

pytestmark = pytest.mark.asyncio

_TERMINAL = [JudgmentStatus.SUPERSEDED, JudgmentStatus.DONE, JudgmentStatus.FAILED]


@pytest.mark.parametrize("terminal", _TERMINAL)
async def test_a_terminal_contest_judgment_refuses_judging_and_done(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    terminal: JudgmentStatus,
) -> None:
    """``set_judgment_judging`` and ``set_judgment_done`` refuse a terminal judgment holding the token."""
    language = _make_language(session)
    await session.flush()
    submission = _make_submission(session, contest_problem, team_user, language)
    await session.flush()
    judgment = _make_judgment(session, submission, status=terminal, attempt_token=TEST_ATTEMPT_TOKEN)
    # A DONE Contest judgment must carry a verdict; the late write must not replace it.
    kept_verdict = Verdict.WA if terminal == JudgmentStatus.DONE else None
    judgment.autojudge_verdict = kept_verdict
    await session.commit()
    judgment_id = str(judgment.id)

    async with open_db(engine) as db:
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_judgment_judging(judgment_id, TEST_ATTEMPT_TOKEN)
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_judgment_done(judgment_id, Verdict.AC, autojudge_only=True, attempt_token=TEST_ATTEMPT_TOKEN)

    row = (
        await session.execute(
            select(
                submission_judgments.c.status,
                submission_judgments.c.autojudge_verdict,
                submission_judgments.c.finished_at,
            ).where(submission_judgments.c.id == judgment_id)
        )
    ).one()
    assert (row.status, row.autojudge_verdict, row.finished_at) == (terminal, kept_verdict, None)


@pytest.mark.parametrize("terminal", _TERMINAL)
async def test_a_terminal_solution_test_run_refuses_running_and_done(
    engine,
    session: AsyncSession,
    judgeable_contest_problem: Problem,
    terminal: JudgmentStatus,
) -> None:
    """``set_solution_test_running`` and ``set_solution_test_done`` refuse a terminal run holding the token."""
    language = _make_language(session, lang_id=f"fence-{uuid.uuid4().hex[:6]}")
    await session.flush()
    run_id = str(uuid.uuid4())
    await session.execute(
        solution_test_runs.insert().values(
            id=run_id,
            problem_id=judgeable_contest_problem.id,
            language_id=language.id,
            source_code="print('x')",
            source_hash="0" * 64,
            source_size_bytes=10,
            status=terminal,
            attempt_token=TEST_ATTEMPT_TOKEN,
            triggered_by_label="judge-1",
        )
    )
    await session.commit()

    async with open_db(engine) as db:
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_solution_test_running(run_id, TEST_ATTEMPT_TOKEN)
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_solution_test_done(run_id, verdict=Verdict.AC, attempt_token=TEST_ATTEMPT_TOKEN)

    row = (
        await session.execute(
            select(solution_test_runs.c.status, solution_test_runs.c.verdict, solution_test_runs.c.finished_at).where(
                solution_test_runs.c.id == run_id
            )
        )
    ).one()
    assert (row.status, row.verdict, row.finished_at) == (terminal, None, None)
