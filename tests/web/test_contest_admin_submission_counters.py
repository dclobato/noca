#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Submission counters on the contest admin counters page."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from shared.db_schema import submission_judgments as submission_judgments_table
from shared.enumerations import JudgmentStatus, Verdict
from web.dependencies import ContestAdminContext
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem
from web.models.submission import Submission, SubmissionJudgment
from web.models.users import User
from web.routes.contest_admin_helpers import SubmissionCounters, _build_submission_counters


async def _make_language(session: AsyncSession) -> Language:
    language = Language(
        id="python3",
        name="Python 3.14",
        icon="python",
        compile_image="noca/test:compile",
        run_image="noca/test:run",
        compile_cmd=["python3", "-m", "py_compile", "/sandbox/source.py"],
        run_cmd=["python3", "-u", "/sandbox/source.py"],
        source_filename="source.py",
        artifact_path="/sandbox/source.py",
        artifact_is_source=True,
        compile_timeout_s=10.0,
        active=True,
    )
    session.add(language)
    await session.flush()
    return language


async def _add_submission(
    session: AsyncSession,
    *,
    problem: Problem,
    team: User,
    language: Language,
    status: JudgmentStatus,
    final_verdict: Verdict | None = None,
) -> Submission:
    """Persist one submission with one judgment in the given status.

    A ``DONE`` judgment requires an autojudge verdict, and the ``before_flush`` hook
    derives ``final_verdict`` from confirmations (``None`` here), so the intended
    final verdict is written with Core SQL, as ``test_judging_service`` does.
    """
    source_code = f"print('{uuid4().hex}')\n"
    submission = Submission(
        problem_id=problem.id,
        team_id=team.id,
        language_id=language.id,
        source_code=source_code,
        source_hash=hashlib.sha256(source_code.encode("utf-8")).hexdigest(),
        source_size_bytes=len(source_code.encode("utf-8")),
        timestamp_seconds=0,
    )
    session.add(submission)
    await session.flush()
    await _add_judgment(session, submission, status, final_verdict)
    return submission


async def _add_judgment(
    session: AsyncSession,
    submission: Submission,
    status: JudgmentStatus,
    final_verdict: Verdict | None = None,
) -> None:
    """Persist one more judgment for an existing submission."""
    judgment = SubmissionJudgment(
        submission_id=submission.id,
        status=status,
        autojudge_verdict=Verdict.WA if status == JudgmentStatus.DONE else None,
    )
    session.add(judgment)
    await session.flush()
    if final_verdict is not None:
        await session.execute(
            update(submission_judgments_table)
            .where(submission_judgments_table.c.id == judgment.id)
            .values(final_verdict=final_verdict.value)
        )
        attributes.set_committed_value(judgment, "final_verdict", final_verdict)


def _partition_sum(counters: SubmissionCounters) -> int:
    """Sum the buckets that together must make up ``total`` (``superseded`` is apart)."""
    return (
        counters.on_queue_autojudge
        + counters.autojudging
        + counters.autojudge_finished
        + counters.failed
        + counters.held
    )


@pytest.mark.asyncio
async def test_run_counters_total_counts_submissions_and_buckets_add_up_to_it(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    contest_problem: Problem,
) -> None:
    language = await _make_language(session)
    statuses: list[tuple[JudgmentStatus, Verdict | None]] = [
        (JudgmentStatus.QUEUED, None),
        (JudgmentStatus.QUEUED, None),
        (JudgmentStatus.DISPATCHED, None),
        (JudgmentStatus.JUDGING, None),
        (JudgmentStatus.DONE, None),
        (JudgmentStatus.DONE, Verdict.AC),
        (JudgmentStatus.DONE, Verdict.WA),
        (JudgmentStatus.FAILED, None),
    ]
    for status, verdict in statuses:
        await _add_submission(
            session,
            problem=contest_problem,
            team=team_user,
            language=language,
            status=status,
            final_verdict=verdict,
        )

    counters = await _build_submission_counters(
        ContestAdminContext(contest=running_contest, session=session, actor=team_user)
    )

    assert counters.total == len(statuses)
    assert counters.on_queue_autojudge == 2
    assert counters.autojudging == 2
    assert counters.on_human_review_queue == 1
    assert counters.done == 2
    assert counters.autojudge_finished == counters.on_human_review_queue + counters.done == 3
    assert counters.failed == 1
    assert counters.superseded == 0
    assert _partition_sum(counters) == counters.total


@pytest.mark.asyncio
async def test_run_counters_rejudges_add_superseded_judgments_but_not_submissions(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    contest_problem: Problem,
) -> None:
    language = await _make_language(session)
    rejudged_once = await _add_submission(
        session,
        problem=contest_problem,
        team=team_user,
        language=language,
        status=JudgmentStatus.SUPERSEDED,
        final_verdict=Verdict.WA,
    )
    await _add_judgment(session, rejudged_once, JudgmentStatus.QUEUED)
    rejudged_twice = await _add_submission(
        session,
        problem=contest_problem,
        team=team_user,
        language=language,
        status=JudgmentStatus.SUPERSEDED,
        final_verdict=Verdict.WA,
    )
    await _add_judgment(session, rejudged_twice, JudgmentStatus.SUPERSEDED, Verdict.WA)
    await _add_judgment(session, rejudged_twice, JudgmentStatus.DONE, Verdict.AC)

    counters = await _build_submission_counters(
        ContestAdminContext(contest=running_contest, session=session, actor=team_user)
    )

    assert counters.total == 2
    assert counters.superseded == 3
    assert counters.on_queue_autojudge == 1
    assert counters.done == 1
    assert _partition_sum(counters) == counters.total


@pytest.mark.asyncio
async def test_run_counters_ignore_other_contests(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    team_user: User,
    contest_problem: Problem,
) -> None:
    language = await _make_language(session)
    await _add_submission(
        session,
        problem=contest_problem,
        team=team_user,
        language=language,
        status=JudgmentStatus.QUEUED,
    )

    counters = await _build_submission_counters(
        ContestAdminContext(contest=stopped_contest, session=session, actor=team_user)
    )

    assert counters.total == 0
    assert _partition_sum(counters) == 0


@pytest.mark.asyncio
async def test_run_counters_are_zero_without_submissions(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    counters = await _build_submission_counters(
        ContestAdminContext(contest=running_contest, session=session, actor=team_user)
    )

    assert counters.total == 0
    assert counters.superseded == 0
    assert _partition_sum(counters) == 0


@pytest.mark.asyncio
async def test_run_counters_hold_is_its_own_bucket(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    contest_problem: Problem,
) -> None:
    """A held judgment leaves the queue/running buckets, and the partition still adds up."""
    from datetime import UTC, datetime

    language = await _make_language(session)
    queued = await _add_submission(
        session, problem=contest_problem, team=team_user, language=language, status=JudgmentStatus.QUEUED
    )
    held = await _add_submission(
        session, problem=contest_problem, team=team_user, language=language, status=JudgmentStatus.JUDGING
    )
    await session.execute(
        update(submission_judgments_table)
        .where(submission_judgments_table.c.submission_id == held.id)
        .values(held_at=datetime.now(UTC), hold_reason="retry_exhausted")
    )
    await session.commit()

    counters = await _build_submission_counters(
        ContestAdminContext(contest=running_contest, session=session, actor=team_user)
    )

    assert queued.id != held.id
    assert (counters.on_queue_autojudge, counters.autojudging, counters.held) == (1, 0, 1)
    assert _partition_sum(counters) == counters.total == 2
