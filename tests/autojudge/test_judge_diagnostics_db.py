#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Judge-mode and standard-row writes of the diagnostics history (#347), on SQLite."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _make_judgment, _make_language, _make_submission
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from autojudge.db import open_db
from autojudge.standard_case_attempts import StandardCaseAttempt
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared.db_schema import judge_case_attempts, judge_dispatches, problems
from shared.enumerations import CaseFailureReason, JudgmentStatus, ProblemValidatorType, Verdict
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import User

pytestmark = pytest.mark.asyncio

OTHER_TOKEN = "worker-test:attempt-2"


async def _judgment(session: AsyncSession, problem: Problem, team: User) -> str:
    language = _make_language(session)
    await session.flush()
    submission = _make_submission(session, problem, team, language)
    await session.flush()
    judgment = _make_judgment(session, submission, status=JudgmentStatus.QUEUED, attempt_token=None)
    await session.commit()
    return str(judgment.id)


def _attempt(dispatch_id: str, ordinal: int = 1) -> StandardCaseAttempt:
    now = datetime.now(UTC)
    return StandardCaseAttempt(
        dispatch_id=dispatch_id,
        ordinal=ordinal,
        attempt_number=1,
        started_at=now,
        finished_at=now,
        duration_ms=5,
        result=None,
        failure_reason=CaseFailureReason.INTERNAL_ERROR,
    )


async def _open(engine, judgment_id: str) -> str:
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-1", TEST_ATTEMPT_TOKEN)
        return await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )


@pytest.mark.parametrize(
    ("validator_type", "mode"),
    [(ProblemValidatorType.INTERACTIVE, "interactive"), (ProblemValidatorType.STANDARD, "standard")],
)
async def test_the_mode_comes_from_the_problem_at_open_time(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    validator_type: ProblemValidatorType,
    mode: str,
) -> None:
    await session.execute(
        update(problems).where(problems.c.id == contest_problem.id).values(validator_type=validator_type)
    )
    await session.commit()
    judgment_id = await _judgment(session, contest_problem, team_user)

    dispatch_id = await _open(engine, judgment_id)

    row = (await session.execute(select(judge_dispatches).where(judge_dispatches.c.id == dispatch_id))).mappings().one()
    assert row["judge_mode"] == mode
    assert row["cases_started_at"] is None


async def test_marking_the_case_loop_keeps_the_first_start(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    dispatch_id = await _open(engine, judgment_id)
    async with open_db(engine) as db:
        await db.mark_dispatch_cases_started(dispatch_id)
        first = (
            await db.connection.execute(
                select(judge_dispatches.c.cases_started_at).where(judge_dispatches.c.id == dispatch_id)
            )
        ).scalar_one()
        await db.mark_dispatch_cases_started(dispatch_id)
        second = (
            await db.connection.execute(
                select(judge_dispatches.c.cases_started_at).where(judge_dispatches.c.id == dispatch_id)
            )
        ).scalar_one()
    assert first is not None and second == first


async def test_a_standalone_case_row_is_written_only_while_the_claim_holds(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    judgment_id = await _judgment(session, contest_problem, team_user)
    dispatch_id = await _open(engine, judgment_id)

    async with open_db(engine) as db:
        await db.record_standard_case_attempt(
            _attempt(dispatch_id, 1), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_standard_case_attempt(
                _attempt(dispatch_id, 2), domain="contest", owner_id=judgment_id, attempt_token=OTHER_TOKEN
            )
        # The refused write was rolled back; the connection still serves the attempt.
        await db.record_standard_case_attempt(
            _attempt(dispatch_id, 3), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
        )

    rows = (
        (
            await session.execute(
                select(judge_case_attempts.c.test_case_ordinal, judge_case_attempts.c.failure_reason)
                .where(judge_case_attempts.c.dispatch_id == dispatch_id)
                .order_by(judge_case_attempts.c.test_case_ordinal)
            )
        )
        .tuples()
        .all()
    )
    assert rows == [(1, "internal_error"), (3, "internal_error")]


async def test_a_failed_standalone_insert_leaves_the_connection_usable(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    """A real statement error (duplicate case key) is rolled back before propagating (F9)."""
    judgment_id = await _judgment(session, contest_problem, team_user)
    dispatch_id = await _open(engine, judgment_id)

    async with open_db(engine) as db:
        await db.record_standard_case_attempt(
            _attempt(dispatch_id, 1), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        with pytest.raises(Exception, match="UNIQUE|unique"):
            await db.record_standard_case_attempt(
                _attempt(dispatch_id, 1), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
            )
        await db.set_judgment_done(judgment_id, Verdict.AC, autojudge_only=True, attempt_token=TEST_ATTEMPT_TOKEN)
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "finished")

    row = (await session.execute(select(judge_dispatches).where(judge_dispatches.c.id == dispatch_id))).mappings().one()
    assert (row["state"], row["end_reason"]) == ("completed", "verdict")


async def test_a_reaper_rerun_keeps_the_discarded_standard_work_apart(
    engine, session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    """Dispatch 1 is abandoned with its case rows and no invented end; dispatch 2 starts clean."""
    judgment_id = await _judgment(session, contest_problem, team_user)
    first = await _open(engine, judgment_id)
    async with open_db(engine) as db:
        await db.record_standard_case_attempt(
            _attempt(first, 1), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
        )
        await db.set_judgment_dispatched(judgment_id, "worker-2", OTHER_TOKEN)
        second = await db.open_judge_dispatch(
            domain="contest",
            owner_id=judgment_id,
            attempt_token=OTHER_TOKEN,
            queue_entry=QueueEntry(requeued_at=datetime.now(UTC), requeue_count=1),
        )
        # The discarded attempt can no longer write into the history.
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_standard_case_attempt(
                _attempt(first, 2), domain="contest", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN
            )

    rows = {
        row["id"]: row
        for row in (
            await session.execute(
                select(judge_dispatches).where(judge_dispatches.c.submission_judgment_id == judgment_id)
            )
        ).mappings()
    }
    assert (rows[first]["state"], rows[first]["end_reason"], rows[first]["finished_at"]) == (
        "abandoned",
        "superseded",
        None,
    )
    assert (rows[second]["state"], rows[second]["queued_at_source"], rows[second]["requeue_count"]) == (
        "active",
        "reaper_requeue",
        1,
    )
    discarded = (
        (
            await session.execute(
                select(judge_case_attempts.c.test_case_ordinal).where(judge_case_attempts.c.dispatch_id == first)
            )
        )
        .scalars()
        .all()
    )
    assert discarded == [1]
