#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Concurrent recovery of one FAILED judgment against a real PostgreSQL (#364).

SQLite ignores ``FOR UPDATE``, so the serialization this issue relies on can
only be shown with separate connections contending. The rows are committed and
removed again in teardown, following the suite's "try, then skip" contract.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.pool import NullPool

from shared.enumerations import JudgmentStatus, ProblemValidatorType, RoleEnum, Verdict
from tests.conftest import skip_unless_schema_at_head
from web.database import create_engine
from web.models import (
    Clarification,
    Contest,
    Language,
    Problem,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchSubmission,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
)
from web.services.judging_service import StaleRejudgeOriginError, queue_limit_change_batch_rejudges, rejudge_submission

REASON = "Fixed the missing test assets."


@dataclass
class _Seed:
    """Identifiers of the committed rows."""

    contest_id: str
    admin_id: str
    problem_id: str
    submission_id: str
    judgment_id: str
    batch_id: str


async def _seed(engine: AsyncEngine, suffix: str, status: JudgmentStatus, verdict: Verdict | None) -> _Seed:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        uber = UberAdmin(username=f"ua-{suffix}", fullname="UA", email_normalizado=f"ua-{suffix}@test.example.com")
        uber.password = "TestPass1!"
        session.add(uber)
        await session.flush()
        contest = Contest(
            contest_name=f"Rejudge {suffix}",
            contest_url="http://test.example.com",
            login_slug=f"rj-{suffix}",
            start_time=datetime.now(UTC) - timedelta(minutes=30),
            duration_minutes=120,
            stop_answers_after=120,
            stop_updating_scoreboard=120,
            clarifications_timeout_minutes=10,
            created_by_uberadmin_id=uber.id,
        )
        session.add(contest)
        await session.flush()
        admin = User(
            username=f"adm-{suffix}", fullname="Admin", role=RoleEnum.ADMIN, contest_id=contest.id,
            created_by_uberadmin_id=uber.id,
        )  # fmt: skip
        admin.password = "TestPass1!"
        team = User(
            username=f"team-{suffix}", fullname="Team", role=RoleEnum.TEAM, contest_id=contest.id,
            created_by_uberadmin_id=uber.id,
        )  # fmt: skip
        team.password = "TestPass1!"
        language = Language(
            id=f"py-{suffix}", name="Python", icon="python", compile_image="c", run_image="r",
            compile_cmd=["true"], run_cmd=["true"], source_filename="main.py", artifact_path="/sandbox/main.py",
            artifact_is_source=True, compile_timeout_s=10.0, active=True,
        )  # fmt: skip
        problem = Problem(
            contest_id=contest.id, title="P", ordinal=1, color="#ff0000", validator_type=ProblemValidatorType.STANDARD
        )
        session.add_all([admin, team, language, problem])
        await session.flush()
        submission = Submission(
            problem_id=problem.id, team_id=team.id, language_id=language.id, source_code="x",
            source_hash=uuid.uuid4().hex * 2, source_size_bytes=1, timestamp_seconds=0,
        )  # fmt: skip
        session.add(submission)
        await session.flush()
        judgment = SubmissionJudgment(
            submission_id=submission.id, status=status, autojudge_verdict=verdict, final_verdict=verdict
        )
        session.add(judgment)
        await session.flush()
        batch = ProblemLimitChangeBatch(contest_id=contest.id, problem_id=problem.id, triggered_by_user_id=admin.id)
        session.add(batch)
        await session.flush()
        if verdict is not None:
            session.add(
                ProblemLimitChangeBatchSubmission(
                    batch_id=batch.id, submission_id=submission.id, language_id=language.id,
                    original_judgment_id=judgment.id, original_final_verdict=verdict, rejudge_status="PENDING",
                )
            )  # fmt: skip
        await session.commit()
        if verdict is not None:
            # The insert hook leaves a verdict to confirmation; settle it as a finished judgment would be.
            await session.execute(
                update(SubmissionJudgment).where(SubmissionJudgment.id == judgment.id).values(final_verdict=verdict)
            )
            await session.commit()
        return _Seed(contest.id, admin.id, problem.id, submission.id, judgment.id, batch.id)


async def _cleanup(engine: AsyncEngine, suffix: str) -> None:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.scalar(select(Contest).where(Contest.login_slug == f"rj-{suffix}"))
        if contest is not None:
            submission_ids = select(Submission.id).join(Problem).where(Problem.contest_id == contest.id)
            await session.execute(
                delete(ProblemLimitChangeBatchSubmission).where(
                    ProblemLimitChangeBatchSubmission.submission_id.in_(submission_ids)
                )
            )
            await session.execute(
                delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.submission_id.in_(submission_ids))
            )
            await session.execute(
                delete(SubmissionJudgment).where(SubmissionJudgment.submission_id.in_(submission_ids))
            )
            await session.execute(
                delete(ProblemLimitChangeBatch).where(ProblemLimitChangeBatch.contest_id == contest.id)
            )
            await session.execute(delete(Submission).where(Submission.id.in_(submission_ids)))
            problem_ids = select(Problem.id).where(Problem.contest_id == contest.id)
            await session.execute(delete(Clarification).where(Clarification.problem_id.in_(problem_ids)))
            await session.execute(delete(Problem).where(Problem.contest_id == contest.id))
            await session.execute(delete(User).where(User.contest_id == contest.id))
            await session.execute(delete(Contest).where(Contest.id == contest.id))
        await session.execute(delete(Language).where(Language.id == f"py-{suffix}"))
        await session.execute(delete(UberAdmin).where(UberAdmin.username == f"ua-{suffix}"))
        await session.commit()


@pytest_asyncio.fixture(params=["failed", "done"])
async def seeded(request: pytest.FixtureRequest) -> AsyncIterator[tuple[AsyncEngine, _Seed]]:
    """Commit one submission with a FAILED (or DONE) judgment; skip when PostgreSQL is unavailable."""
    engine = create_engine(poolclass=NullPool)
    safe_url = engine.url.render_as_string(hide_password=True)
    suffix = uuid.uuid4().hex[:8]
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise unwrapped errors here
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        try:
            await skip_unless_schema_at_head(connection, safe_url)
        finally:
            await connection.close()
        failed = request.param == "failed"
        yield (
            engine,
            await _seed(
                engine,
                suffix,
                JudgmentStatus.FAILED if failed else JudgmentStatus.DONE,
                None if failed else Verdict.TLE,
            ),
        )
    finally:
        try:
            await _cleanup(engine, suffix)
        finally:
            await engine.dispose()


async def _request(engine: AsyncEngine, seed: _Seed, origin: str) -> str:
    """Run one independent request on its own connection; return ``ok`` or ``stale``."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.get(Contest, seed.contest_id)
        admin = await session.get(User, seed.admin_id)
        try:
            await rejudge_submission(
                session, seed.submission_id, admin, contest, reason=REASON, expected_judgment_id=origin
            )
        except StaleRejudgeOriginError:
            await session.rollback()
            return "stale"
        await session.commit()
        return "ok"


async def _judgments(engine: AsyncEngine, seed: _Seed) -> list[SubmissionJudgment]:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        return list(
            (
                await session.scalars(
                    select(SubmissionJudgment).where(SubmissionJudgment.submission_id == seed.submission_id)
                )
            ).all()
        )


async def test_concurrent_individual_requests_create_one_successor(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Two simultaneous requests for one origin yield exactly one successor."""
    engine, seed = seeded
    outcomes = await asyncio.gather(*(_request(engine, seed, seed.judgment_id) for _ in range(4)))
    assert sorted(outcomes) == ["ok", "stale", "stale", "stale"]
    judgments = await _judgments(engine, seed)
    assert len(judgments) == 2
    assert {j.status for j in judgments} == {JudgmentStatus.SUPERSEDED, JudgmentStatus.QUEUED}


async def test_stale_page_is_rejected_after_the_successor_finished(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """A request that waited on the lock behind a finished successor does not replace it."""
    engine, seed = seeded
    assert await _request(engine, seed, seed.judgment_id) == "ok"
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        successor = (
            await session.scalars(
                select(SubmissionJudgment).where(
                    SubmissionJudgment.submission_id == seed.submission_id,
                    SubmissionJudgment.status == JudgmentStatus.QUEUED,
                )
            )
        ).one()
        successor.status, successor.autojudge_verdict, successor.final_verdict = (
            JudgmentStatus.DONE,
            Verdict.AC,
            Verdict.AC,
        )
        await session.commit()
    assert await _request(engine, seed, seed.judgment_id) == "stale"
    judgments = await _judgments(engine, seed)
    assert len(judgments) == 2 and any(j.status == JudgmentStatus.DONE for j in judgments)


@pytest.mark.parametrize("seeded", ["done"], indirect=True)
async def test_individual_and_batch_requests_create_one_successor(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """An individual request racing a limit-change batch on the same judgment supersedes it once."""
    engine, seed = seeded

    async def batch() -> int:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            contest = await session.get(Contest, seed.contest_id)
            admin = await session.get(User, seed.admin_id)
            batch_row = await session.get(ProblemLimitChangeBatch, seed.batch_id)
            queued = await queue_limit_change_batch_rejudges(session, batch_row, contest, admin, None)
            await session.commit()
            return len(queued)

    individual, queued = await asyncio.gather(_request(engine, seed, seed.judgment_id), batch())
    assert (individual == "ok") != (queued == 1)
    assert len(await _judgments(engine, seed)) == 2
