#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Concurrent failure-recovery batches against a real PostgreSQL (#366).

SQLite ignores ``FOR UPDATE``, so the serialization these batches rely on can
only be shown with separate connections contending. Rows are committed and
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
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.pool import NullPool

from shared.enumerations import JudgmentStatus, ProblemValidatorType, RoleEnum
from tests.conftest import skip_unless_schema_at_head
from web.database import create_engine
from web.models import (
    Clarification,
    Contest,
    JudgmentRecoveryBatch,
    JudgmentRecoveryBatchItem,
    Language,
    Problem,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
)
from web.services.judging_service import StaleRejudgeOriginError, rejudge_submission
from web.services.judging_service.failure_recovery_confirm import confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import (
    PREPARED_BATCH_TTL,
    prepare_recovery_batch,
    prune_abandoned_batches,
)
from web.services.judging_service.failure_selection import FailureFilters

REASON = "Fixed the missing test assets."


@dataclass
class _Seed:
    """Identifiers of the committed rows."""

    suffix: str
    contest_id: str
    admin_id: str
    other_admin_id: str
    submission_ids: list[str]


async def _seed(engine: AsyncEngine, suffix: str) -> _Seed:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        uber = UberAdmin(username=f"ua-{suffix}", fullname="UA", email_normalizado=f"ua-{suffix}@test.example.com")
        uber.password = "TestPass1!"
        session.add(uber)
        await session.flush()
        contest = Contest(
            contest_name=f"Recovery {suffix}", contest_url="http://test.example.com", login_slug=f"fr-{suffix}",
            start_time=datetime.now(UTC) - timedelta(minutes=30), duration_minutes=120, stop_answers_after=120,
            stop_updating_scoreboard=120, clarifications_timeout_minutes=10, created_by_uberadmin_id=uber.id,
        )  # fmt: skip
        session.add(contest)
        await session.flush()
        users = [
            User(
                username=f"{role}-{suffix}",
                fullname=role,
                role=rolename,
                contest_id=contest.id,
                created_by_uberadmin_id=uber.id,
            )  # fmt: skip
            for role, rolename in (("adm", RoleEnum.ADMIN), ("adm2", RoleEnum.ADMIN), ("team", RoleEnum.TEAM))
        ]
        for user in users:
            user.password = "TestPass1!"
        language = Language(
            id=f"py-{suffix}", name="Python", icon="python", compile_image="c", run_image="r",
            compile_cmd=["true"], run_cmd=["true"], source_filename="main.py", artifact_path="/sandbox/main.py",
            artifact_is_source=True, compile_timeout_s=10.0, active=True,
        )  # fmt: skip
        problem = Problem(
            contest_id=contest.id, title="P", ordinal=1, color="#ff0000", validator_type=ProblemValidatorType.STANDARD
        )
        session.add_all([*users, language, problem])
        await session.flush()
        ids = []
        for _ in range(3):
            submission = Submission(
                problem_id=problem.id, team_id=users[2].id, language_id=language.id, source_code="x",
                source_hash=uuid.uuid4().hex * 2, source_size_bytes=1, timestamp_seconds=0,
            )  # fmt: skip
            session.add(submission)
            await session.flush()
            session.add(SubmissionJudgment(submission_id=submission.id, status=JudgmentStatus.FAILED))
            ids.append(submission.id)
        await session.commit()
        return _Seed(suffix, contest.id, users[0].id, users[1].id, ids)


async def _cleanup(engine: AsyncEngine, suffix: str) -> None:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.scalar(select(Contest).where(Contest.login_slug == f"fr-{suffix}"))
        if contest is not None:
            sub_ids = select(Submission.id).join(Problem).where(Problem.contest_id == contest.id)
            batch_ids = select(JudgmentRecoveryBatch.id).where(JudgmentRecoveryBatch.contest_id == contest.id)
            await session.execute(
                delete(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.submission_id.in_(sub_ids))
            )
            await session.execute(
                delete(JudgmentRecoveryBatchItem).where(JudgmentRecoveryBatchItem.batch_id.in_(batch_ids))
            )
            await session.execute(delete(JudgmentRecoveryBatch).where(JudgmentRecoveryBatch.contest_id == contest.id))
            await session.execute(delete(SubmissionJudgment).where(SubmissionJudgment.submission_id.in_(sub_ids)))
            await session.execute(delete(Submission).where(Submission.id.in_(sub_ids)))
            problem_ids = select(Problem.id).where(Problem.contest_id == contest.id)
            await session.execute(delete(Clarification).where(Clarification.problem_id.in_(problem_ids)))
            await session.execute(delete(Problem).where(Problem.contest_id == contest.id))
            await session.execute(delete(User).where(User.contest_id == contest.id))
            await session.execute(delete(Contest).where(Contest.id == contest.id))
        await session.execute(delete(Language).where(Language.id == f"py-{suffix}"))
        await session.execute(delete(UberAdmin).where(UberAdmin.username == f"ua-{suffix}"))
        await session.commit()


@pytest_asyncio.fixture
async def seeded() -> AsyncIterator[tuple[AsyncEngine, _Seed]]:
    """Commit a contest with three failed submissions; skip when PostgreSQL is unavailable."""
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
        yield engine, await _seed(engine, suffix)
    finally:
        try:
            await _cleanup(engine, suffix)
        finally:
            await engine.dispose()


async def _prepare(engine: AsyncEngine, seed: _Seed, actor_id: str) -> str:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(User, actor_id)
        batch = await prepare_recovery_batch(session, contest, actor, filters=FailureFilters(), submission_ids=None)
        await session.commit()
        return batch.id


async def _confirm(engine: AsyncEngine, seed: _Seed, actor_id: str, batch_id: str) -> tuple[int, int, bool]:
    """Return ``(recovered, skipped, already_completed)`` for one independent confirmation."""
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        contest = await session.get(Contest, seed.contest_id)
        actor = await session.get(User, actor_id)
        outcome = await confirm_recovery_batch(session, contest, actor, batch_id, reason=REASON)
        await session.commit()
        return len(outcome.successors), outcome.batch.skipped_count, outcome.already_completed


async def _queued(engine: AsyncEngine, seed: _Seed) -> int:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        rows = await session.scalars(
            select(SubmissionJudgment).where(
                SubmissionJudgment.submission_id.in_(seed.submission_ids),
                SubmissionJudgment.status == JudgmentStatus.QUEUED,
            )
        )
        return len(rows.all())


async def test_double_confirmation_creates_one_successor_per_origin(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded
    batch_id = await _prepare(engine, seed, seed.admin_id)
    results = await asyncio.gather(*(_confirm(engine, seed, seed.admin_id, batch_id) for _ in range(4)))
    assert sorted(r[0] for r in results) == [0, 0, 0, 3]
    assert sum(1 for r in results if r[2]) == 3
    assert await _queued(engine, seed) == 3


async def test_two_overlapping_batches_never_duplicate_a_successor(seeded: tuple[AsyncEngine, _Seed]) -> None:
    engine, seed = seeded
    first = await _prepare(engine, seed, seed.admin_id)
    second = await _prepare(engine, seed, seed.other_admin_id)
    results = await asyncio.gather(
        _confirm(engine, seed, seed.admin_id, first), _confirm(engine, seed, seed.other_admin_id, second)
    )
    assert sorted(r[0] for r in results) == [0, 3]
    assert await _queued(engine, seed) == 3
    assert sorted(r[1] for r in results) == [0, 3]


async def test_batch_racing_an_individual_recovery(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Both requests decided to recover the same origin; whoever loses the lock is rejected or skipped."""
    engine, seed = seeded
    batch_id = await _prepare(engine, seed, seed.admin_id)
    # The origin is captured before the race, as a page the operator was looking at would carry it.
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        origin = await session.scalar(
            select(SubmissionJudgment.id).where(
                SubmissionJudgment.submission_id == seed.submission_ids[0],
                SubmissionJudgment.status == JudgmentStatus.FAILED,
            )
        )

    async def individual() -> str:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            contest = await session.get(Contest, seed.contest_id)
            admin = await session.get(User, seed.other_admin_id)
            try:
                await rejudge_submission(
                    session, seed.submission_ids[0], admin, contest, reason=REASON, expected_judgment_id=origin
                )
            except StaleRejudgeOriginError:
                await session.rollback()
                return "stale"
            await session.commit()
            return "ok"

    batch, single = await asyncio.gather(_confirm(engine, seed, seed.admin_id, batch_id), individual())
    assert await _queued(engine, seed) == 3
    assert (batch[0], batch[1], single) in {(3, 0, "stale"), (2, 1, "ok")}


async def test_batch_waits_for_an_individual_request_holding_the_lock(
    seeded: tuple[AsyncEngine, _Seed],
) -> None:
    """Individual request first: the batch waits, then skips that origin and recovers the rest."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)
    batch_id = await _prepare(engine, seed, seed.admin_id)
    origin = await _failed_origin(engine, seed, seed.submission_ids[0])

    async with factory() as first, factory() as second:
        contest = await first.get(Contest, seed.contest_id)
        admin = await first.get(User, seed.other_admin_id)
        await rejudge_submission(
            first, seed.submission_ids[0], admin, contest, reason=REASON, expected_judgment_id=origin
        )
        batch_task = asyncio.create_task(
            confirm_recovery_batch(
                second,
                await second.get(Contest, seed.contest_id),
                await second.get(User, seed.admin_id),
                batch_id,
                reason=REASON,
            )
        )
        await asyncio.sleep(0.3)  # the batch is now waiting on the submission lock the individual request holds
        assert not batch_task.done()
        await first.commit()
        outcome = await batch_task
        await second.commit()
    assert (len(outcome.successors), outcome.batch.skipped_count) == (2, 1)
    assert await _queued(engine, seed) == 3


async def test_individual_request_waits_for_a_batch_holding_the_lock(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """Batch first: the individual request waits, then is rejected as stale for the origin the batch replaced."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)
    second_origin = await _failed_origin(engine, seed, seed.submission_ids[1])
    batch2 = await _prepare(engine, seed, seed.admin_id)
    async with factory() as holder, factory() as individual:
        contest = await holder.get(Contest, seed.contest_id)
        outcome2 = await confirm_recovery_batch(
            holder, contest, await holder.get(User, seed.admin_id), batch2, reason=REASON
        )
        waiting = asyncio.create_task(
            rejudge_submission(
                individual,
                seed.submission_ids[1],
                await individual.get(User, seed.other_admin_id),
                await individual.get(Contest, seed.contest_id),
                reason=REASON,
                expected_judgment_id=second_origin,
            )
        )
        await asyncio.sleep(0.3)  # the individual request waits on the submission lock the batch holds
        assert not waiting.done()
        await holder.commit()
        with pytest.raises(StaleRejudgeOriginError):
            await waiting
        await individual.rollback()
    assert len(outcome2.successors) == 3
    assert await _queued(engine, seed) == 3


async def _failed_origin(engine: AsyncEngine, seed: _Seed, submission_id: str) -> str:
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        origin = await session.scalar(
            select(SubmissionJudgment.id).where(
                SubmissionJudgment.submission_id == submission_id, SubmissionJudgment.status == JudgmentStatus.FAILED
            )
        )
        assert origin is not None
        return str(origin)


async def test_pruning_skips_a_batch_that_is_being_confirmed(seeded: tuple[AsyncEngine, _Seed]) -> None:
    """A prune that finds the batch aged out while a confirmation holds it neither deletes nor blocks on it."""
    engine, seed = seeded
    factory = async_sessionmaker(engine, expire_on_commit=False)
    batch_id = await _prepare(engine, seed, seed.admin_id)
    far_future = datetime.now(UTC) + PREPARED_BATCH_TTL + timedelta(days=1)

    async with factory() as confirming, factory() as pruning:
        contest = await confirming.get(Contest, seed.contest_id)
        admin = await confirming.get(User, seed.admin_id)
        outcome = await confirm_recovery_batch(confirming, contest, admin, batch_id, reason=REASON)
        # The confirmation has applied everything but not committed: it holds the batch row lock.
        removed_while_locked = await prune_abandoned_batches(
            pruning, await pruning.get(Contest, seed.contest_id), now=far_future
        )
        await pruning.commit()
        await confirming.commit()
    assert removed_while_locked == 0 and len(outcome.successors) == 3

    async with factory() as session:
        batch = await session.get(JudgmentRecoveryBatch, batch_id)
        items = (
            await session.scalars(
                select(JudgmentRecoveryBatchItem).where(JudgmentRecoveryBatchItem.batch_id == batch_id)
            )
        ).all()
        audits = (
            await session.scalars(
                select(SubmissionJudgmentAudit).where(
                    SubmissionJudgmentAudit.recovery_batch_id == batch_id,
                    SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED",
                )
            )
        ).all()
        # A completed batch is the audit trail of an executed operation: later prunes never remove it.
        later = await prune_abandoned_batches(session, await session.get(Contest, seed.contest_id), now=far_future)
    assert batch is not None and batch.status == "COMPLETED" and later == 0
    assert [i.result for i in items] == ["RECOVERED"] * 3 and len(audits) == 3
    assert await _queued(engine, seed) == 3
