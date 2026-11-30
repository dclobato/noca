#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A snapshot that cannot be taken in time goes through each job's failure accounting.

The snapshot runs after the attempt's claim, so a lock timeout is counted against
that attempt: a judgment is retried and held once its budget is spent, while a
solution test or profiling run ends ``FAILED``.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _autojudge_db_seeds import _make_arena_user
from _autojudge_worker_fakes import _FakeValkey, _make_language
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from autojudge.db import DatabaseAccess, open_db
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.worker import _dispatch_job
from shared.db_schema import solution_test_runs
from shared.enumerations import JudgmentStatus, ProblemValidatorType, ProfilingStatus
from shared.language_registry import default_language_registry
from shared.queue_schema import JobKind
from web.models import ProfilingRun
from web.models.submission import SubmissionJudgment

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _timed_out_snapshot(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every snapshot fail as an expired ``lock_timeout`` does."""
    calls: list[str] = []

    async def timed_out(self: DatabaseAccess, domain: str, problem_id: str) -> None:
        calls.append(domain)
        raise JudgeOperationalError(OperationalFailureReason.DATABASE, "an editor Save held the problem")

    monkeypatch.setattr(DatabaseAccess, "load_test_case_snapshot", timed_out)
    return calls


async def _dispatch(engine: AsyncEngine, job_id: str, job_kind: str) -> None:
    async with open_db(engine) as db:
        await _dispatch_job(
            job_id=job_id,
            job_kind=job_kind,
            db=db,
            valkey=_FakeValkey(),
            pool_manager=AsyncMock(),
            language_registry=default_language_registry(),
            docker_client=AsyncMock(),
            executor=None,
            wid="worker-1",
        )


@pytest.mark.parametrize(("max_requeues", "held"), [(3, False), (0, True)], ids=["retried", "held-at-budget"])
async def test_contest_snapshot_timeout_is_counted_against_the_claimed_attempt(
    engine: AsyncEngine,
    session: AsyncSession,
    seed_data: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    _timed_out_snapshot: list[str],
    max_requeues: int,
    held: bool,
) -> None:
    monkeypatch.setattr("autojudge.dispatch.settings.REAPER_MAX_REQUEUE_COUNT", max_requeues)
    judgment_id = seed_data["judgment"].id
    await session.close()

    await _dispatch(engine, judgment_id, JobKind.SUBMISSION)

    async with AsyncSession(engine) as reader:
        judgment = await reader.get(SubmissionJudgment, judgment_id)
        assert judgment is not None
        assert _timed_out_snapshot == ["contest"]
        assert judgment.status == JudgmentStatus.DISPATCHED
        assert (judgment.operational_attempt_count, judgment.last_operational_reason) == (1, "database")
        assert (judgment.held_at is not None) is held


@pytest.mark.parametrize(("max_requeues", "held"), [(3, False), (0, True)], ids=["retried", "held-at-budget"])
async def test_arena_snapshot_timeout_is_counted_against_the_claimed_attempt(
    engine: AsyncEngine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    _timed_out_snapshot: list[str],
    max_requeues: int,
    held: bool,
) -> None:
    monkeypatch.setattr("autojudge.dispatch.settings.REAPER_MAX_REQUEUE_COUNT", max_requeues)
    language = _make_language(session)
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=3,
        title="Timeout",
        owner_id=user.id,
        problem_statement="<p>x</p>",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(problem)
    await session.flush()
    submission = ArenaSubmission(
        user_id=user.id,
        problem_id=problem.id,
        language_id=language.id,
        source_code="x",
        source_hash="c" * 64,
        source_size_bytes=1,
    )
    session.add(submission)
    await session.flush()
    judgment = ArenaSubmissionJudgment(submission_id=submission.id, status=JudgmentStatus.QUEUED.value)
    session.add(judgment)
    await session.commit()
    judgment_id = judgment.id
    await session.close()

    await _dispatch(engine, judgment_id, JobKind.ARENA_SUBMISSION)

    async with AsyncSession(engine) as reader:
        stored = await reader.get(ArenaSubmissionJudgment, judgment_id)
        assert stored is not None
        assert _timed_out_snapshot == ["arena"]
        assert stored.status == JudgmentStatus.DISPATCHED.value
        assert (stored.operational_attempt_count, stored.last_operational_reason) == (1, "database")
        assert (stored.held_at is not None) is held


async def test_solution_test_snapshot_timeout_fails_the_run(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    run_id = str(uuid.uuid4())
    await session.execute(
        solution_test_runs.insert().values(
            id=run_id,
            problem_id=seed_data["problem"].id,
            language_id=seed_data["language"].id,
            source_code="x",
            source_hash="0" * 64,
            source_size_bytes=1,
            status=JudgmentStatus.QUEUED,
            triggered_by_label="judge-1",
        )
    )
    await session.commit()
    await session.close()

    await _dispatch(engine, run_id, JobKind.SOLUTION_TEST)

    async with engine.connect() as conn:
        run = (await conn.execute(select(solution_test_runs))).mappings().one()
    assert run["status"] == JudgmentStatus.FAILED
    assert "an editor Save held the problem" in run["error_message"]


async def test_profiling_snapshot_timeout_fails_the_run(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    source = "int main() { return 0; }"
    run = ProfilingRun(
        problem_id=seed_data["problem"].id,
        language_id=seed_data["language"].id,
        source_code=source,
        source_hash=hashlib.sha256(source.encode()).hexdigest(),
        status=ProfilingStatus.QUEUED,
        safety_factor=1.5,
    )
    session.add(run)
    await session.commit()
    run_id = run.id
    await session.close()

    await _dispatch(engine, run_id, JobKind.PROFILING)

    async with AsyncSession(engine) as reader:
        stored = await reader.get(ProfilingRun, run_id)
        assert stored is not None
        assert stored.status == ProfilingStatus.FAILED
        assert "an editor Save held the problem" in (stored.error_message or "")
