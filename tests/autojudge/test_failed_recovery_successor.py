#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A recovered FAILED judgment: stale attempts cannot touch its successor, reconcile finds it (#364)."""

from __future__ import annotations

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _make_judgment, _make_language, _make_submission
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from autojudge.db import open_db
from autojudge.types import JobNotDispatchable
from shared.enumerations import JudgmentStatus
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.submission import SubmissionJudgment
from web.models.users import User
from web.services.judging_service import rejudge_submission


async def _recovered(
    session: AsyncSession, contest: Contest, problem: Problem, team: User, admin: User
) -> tuple[str, str, str]:
    """Recover a FAILED judgment through the service; return submission, old and new judgment ids."""
    language = _make_language(session)
    await session.flush()
    submission = _make_submission(session, problem, team, language)
    await session.flush()
    old = _make_judgment(session, submission, status=JudgmentStatus.FAILED)
    await session.flush()
    new = await rejudge_submission(
        session, submission.id, admin, contest, reason="Fixed the missing assets.", expected_judgment_id=old.id
    )
    await session.commit()
    return submission.id, old.id, new.id


async def test_old_attempt_and_queue_message_do_not_touch_the_successor(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
) -> None:
    """A message for the superseded judgment is not dispatchable and the successor stays queued."""
    _, old_id, new_id = await _recovered(session, running_contest, contest_problem, team_user, admin_user)
    async with open_db(engine) as db:
        with pytest.raises(JobNotDispatchable):
            await db.set_judgment_dispatched(
                old_id, "old-worker", TEST_ATTEMPT_TOKEN, contest_start_time=running_contest.start_time
            )
    async with async_sessionmaker(engine, expire_on_commit=False)() as check:
        old, new = await check.get(SubmissionJudgment, old_id), await check.get(SubmissionJudgment, new_id)
        assert old is not None and new is not None
        assert (old.status, new.status) == (JudgmentStatus.SUPERSEDED, JudgmentStatus.QUEUED)
        assert (new.worker_id, new.autojudge_verdict, new.final_verdict) == (None, None, None)


async def test_reconcile_lists_only_the_successor_when_publication_was_lost(
    engine,
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
) -> None:
    """If the enqueue after commit never happened, reconcile recovers exactly the successor."""
    submission_id, _, new_id = await _recovered(session, running_contest, contest_problem, team_user, admin_user)
    async with open_db(engine) as db:
        jobs = await db.list_recoverable_submission_jobs()
    mine = [job for job in jobs if job.payload.submission_id == submission_id]
    assert [job.payload.judgment_id for job in mine] == [new_id]
    assert mine[0].status == JudgmentStatus.QUEUED
