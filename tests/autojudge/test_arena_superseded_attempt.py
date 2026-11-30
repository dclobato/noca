#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A superseded Arena attempt cannot write over its judgment (#372).

Before the fix, an Arena force rejudge superseded a running judgment without
revoking its claim, and the worker's ``JUDGING``/``DONE`` writes were fenced on
the token only: the old attempt revived the superseded judgment as ``DONE``
next to the new ``QUEUED`` one, and closed its dispatch ``completed/verdict``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _autojudge_db_seeds import TEST_ATTEMPT_TOKEN, _add_arena_tc, _make_arena_user, _make_language
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.models.arena_notifications import ArenaNotification
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment, ArenaUserSolvedProblem
from arena.services import admin_submission_service
from arena.services.admin_submission_service import ArenaRejudgeInFlightError
from autojudge.db import open_db
from autojudge.operational import OperationalFailureReason
from autojudge.types import JudgmentOwnershipLost, QueuedArenaSubmission, QueueEntry
from shared.db_schema import arena_submission_test_results, judge_case_attempts, judge_dispatches
from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.judge_diagnostics_retention import RetentionDomain, prune_expired_batch

pytestmark = pytest.mark.asyncio


class _Seed:
    """Ids of one seeded Arena submission and its first judgment."""

    def __init__(self, submission_id: str, judgment_id: str, user_id: str, test_case_id: str) -> None:
        self.submission_id = submission_id
        self.judgment_id = judgment_id
        self.user_id = user_id
        self.test_case_id = test_case_id


async def _seed(session: AsyncSession, status: JudgmentStatus = JudgmentStatus.QUEUED) -> _Seed:
    """Insert an Arena problem, one submission and its judgment in ``status``."""
    lang = _make_language(session, lang_id=f"arena-372-{uuid.uuid4().hex[:6]}")
    user = _make_arena_user(session)
    await session.flush()
    problem = ArenaProblem(
        arena_number=372,
        title="Superseded Attempt",
        owner_id=user.id,
        problem_statement="<p>Echo.</p>",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(problem)
    await session.flush()
    test_case = _add_arena_tc(session, problem.id, 1)
    submission = ArenaSubmission(
        user_id=user.id,
        problem_id=problem.id,
        language_id=lang.id,
        source_code="print(input())",
        source_hash="a" * 64,
        source_size_bytes=14,
    )
    session.add(submission)
    await session.flush()
    judgment = ArenaSubmissionJudgment(submission_id=submission.id, status=status.value)
    session.add(judgment)
    await session.commit()
    return _Seed(submission.id, judgment.id, user.id, test_case.id)


async def _dispatch(engine, judgment_id: str) -> QueuedArenaSubmission:
    """Claim the judgment with ``TEST_ATTEMPT_TOKEN``, open its dispatch and load its payload."""
    async with open_db(engine) as db:
        await db.set_arena_judgment_dispatched(judgment_id, "worker-old", TEST_ATTEMPT_TOKEN)
        await db.open_judge_dispatch(
            domain="arena", owner_id=judgment_id, attempt_token=TEST_ATTEMPT_TOKEN, queue_entry=QueueEntry()
        )
        return await db.get_arena_submission_for_judging(judgment_id)


async def _judgments(session: AsyncSession, submission_id: str) -> list[tuple[str, str, str | None]]:
    """Return ``(id, status, attempt_token)`` of every judgment of a submission, oldest first."""
    session.expire_all()
    rows = await session.execute(
        select(ArenaSubmissionJudgment.id, ArenaSubmissionJudgment.status, ArenaSubmissionJudgment.attempt_token)
        .where(ArenaSubmissionJudgment.submission_id == submission_id)
        .order_by(ArenaSubmissionJudgment.created_at)
    )
    return [(row.id, row.status, row.attempt_token) for row in rows]


async def _dispatch_state(session: AsyncSession) -> tuple[str, str | None]:
    """Return the state and end reason of the test attempt's dispatch."""
    row = (
        await session.execute(
            select(judge_dispatches.c.state, judge_dispatches.c.end_reason).where(
                judge_dispatches.c.attempt_token == TEST_ATTEMPT_TOKEN
            )
        )
    ).one()
    return row.state, row.end_reason


async def _prune_aged(session: AsyncSession, judgment_id: str) -> tuple[int, int]:
    """Age the judgment's dispatches past a 90-day window and run one prune batch.

    Returns:
        How many owners the batch deleted, and how many dispatches of this
        judgment remain afterwards.
    """
    now = datetime.now(UTC)
    await session.execute(
        update(judge_dispatches)
        .where(judge_dispatches.c.arena_judgment_id == judgment_id)
        .values(dispatched_at=now - timedelta(days=100))
    )
    await session.commit()
    batch = await prune_expired_batch(session, domain=RetentionDomain.ARENA, cutoff=now - timedelta(days=90))
    await session.commit()
    remaining = await session.scalar(
        select(func.count()).select_from(judge_dispatches).where(judge_dispatches.c.arena_judgment_id == judgment_id)
    )
    return batch.owners, int(remaining or 0)


async def _assert_old_attempt_is_refused(engine, seed: _Seed, payload: QueuedArenaSubmission) -> None:
    """Every write the old attempt still tries is refused as a lost claim."""
    async with open_db(engine) as db:
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_arena_judgment_judging(seed.judgment_id, TEST_ATTEMPT_TOKEN)
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_arena_judgment_done(payload, Verdict.AC, attempt_token=TEST_ATTEMPT_TOKEN)


async def test_force_rejudge_refuses_a_running_judgment_and_the_attempt_finishes_it(
    engine, session: AsyncSession
) -> None:
    """The reproduction of #372, after the fix: the running judgment is left alone."""
    seed = await _seed(session)
    payload = await _dispatch(engine, seed.judgment_id)

    with pytest.raises(ArenaRejudgeInFlightError):
        await admin_submission_service.force_rejudge_arena_submission(session, submission_id=seed.submission_id)
    await session.rollback()

    async with open_db(engine) as db:
        await db.set_arena_judgment_judging(seed.judgment_id, TEST_ATTEMPT_TOKEN)
        await db.set_arena_judgment_done(payload, Verdict.AC, attempt_token=TEST_ATTEMPT_TOKEN)
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "finished")

    assert await _judgments(session, seed.submission_id) == [
        (seed.judgment_id, JudgmentStatus.DONE.value, TEST_ATTEMPT_TOKEN)
    ]
    assert await _dispatch_state(session) == ("completed", "verdict")


@pytest.mark.parametrize("terminal", [JudgmentStatus.SUPERSEDED, JudgmentStatus.DONE, JudgmentStatus.FAILED])
async def test_a_terminal_row_keeping_the_token_refuses_judging_and_done(
    engine, session: AsyncSession, terminal: JudgmentStatus
) -> None:
    """The status fence alone refuses: the row still stores the attempt's own token."""
    seed = await _seed(session)
    payload = await _dispatch(engine, seed.judgment_id)
    await session.execute(
        update(ArenaSubmissionJudgment)
        .where(ArenaSubmissionJudgment.id == seed.judgment_id)
        .values(status=terminal.value)
    )
    await session.commit()

    await _assert_old_attempt_is_refused(engine, seed, payload)

    session.expire_all()
    judgment = await session.get(ArenaSubmissionJudgment, seed.judgment_id)
    assert judgment is not None
    assert (judgment.status, judgment.attempt_token) == (terminal.value, TEST_ATTEMPT_TOKEN)
    assert judgment.final_verdict is None
    assert judgment.finished_at is None
    notifications = await session.scalar(
        select(func.count()).select_from(ArenaNotification).where(ArenaNotification.user_id == seed.user_id)
    )
    assert notifications == 0
    solved = await session.scalar(
        select(func.count()).select_from(ArenaUserSolvedProblem).where(ArenaUserSolvedProblem.user_id == seed.user_id)
    )
    assert solved == 0


async def test_a_refused_superseded_attempt_closes_its_dispatch_and_is_pruned(engine, session: AsyncSession) -> None:
    """After the refusal the dispatch is interrupted, so retention rule 3 no longer keeps it."""
    seed = await _seed(session)
    payload = await _dispatch(engine, seed.judgment_id)
    await session.execute(
        update(ArenaSubmissionJudgment)
        .where(ArenaSubmissionJudgment.id == seed.judgment_id)
        .values(status=JudgmentStatus.SUPERSEDED.value)
    )
    await session.commit()

    await _assert_old_attempt_is_refused(engine, seed, payload)
    async with open_db(engine) as db:
        await db.close_judge_dispatch(TEST_ATTEMPT_TOKEN, "ownership_lost")

    assert await _dispatch_state(session) == ("interrupted", "ownership_lost")
    assert await _prune_aged(session, seed.judgment_id) == (1, 0)


async def test_force_rejudge_revokes_the_claim_a_held_judgment_kept(engine, session: AsyncSession) -> None:
    """The operational hold keeps the token; superseding the held row must clear it.

    The worker is treated as dead after the hold: its dispatch is never closed
    and stays ``active``. Once the claim is cleared every late write of that
    attempt is refused, and the abandoned history becomes prunable.
    """
    seed = await _seed(session)
    payload = await _dispatch(engine, seed.judgment_id)
    async with open_db(engine) as db:
        outcome = await db.record_arena_operational_failure(
            seed.judgment_id,
            attempt_token=TEST_ATTEMPT_TOKEN,
            reason=OperationalFailureReason.UNEXPECTED.value,
            max_requeues=0,
            retry_delay_seconds=0,
        )
    assert outcome == "held"
    session.expire_all()
    held = await session.get(ArenaSubmissionJudgment, seed.judgment_id)
    assert held is not None
    assert held.held_at is not None
    assert held.attempt_token == TEST_ATTEMPT_TOKEN, "precondition: this hold path keeps the claim"

    job = await admin_submission_service.force_rejudge_arena_submission(session, submission_id=seed.submission_id)
    await session.commit()
    assert job is not None

    rows = await _judgments(session, seed.submission_id)
    assert rows[0] == (seed.judgment_id, JudgmentStatus.SUPERSEDED.value, None)
    assert rows[1] == (job.judgment_id, JudgmentStatus.QUEUED.value, None)

    await _assert_old_attempt_is_refused(engine, seed, payload)
    async with open_db(engine) as db:
        with pytest.raises(JudgmentOwnershipLost):
            await db.insert_arena_test_result(
                judgment_id=seed.judgment_id,
                test_case_id=seed.test_case_id,
                test_case_ordinal=1,
                verdict=Verdict.WA,
                wall_time_ms=1,
                memory_kb=1,
                exit_code=0,
                exit_signal=None,
                stdout_excerpt=b"",
                stderr_excerpt=b"",
                attempt_token=TEST_ATTEMPT_TOKEN,
            )
    results = await session.scalar(
        select(func.count())
        .select_from(arena_submission_test_results)
        .where(arena_submission_test_results.c.judgment_id == seed.judgment_id)
    )
    assert results == 0

    assert (await _dispatch_state(session))[0] == "active"
    assert await _prune_aged(session, seed.judgment_id) == (1, 0)
    cases = await session.scalar(select(func.count()).select_from(judge_case_attempts))
    assert cases == 0


async def test_a_live_replacement_claim_owns_the_test_data_generation(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    """Redispatch clears the old attempt's provenance; only the new claim may record its own (#14)."""
    seed = await _seed(session)
    await _dispatch(engine, seed.judgment_id)
    replacement = "worker-new:attempt"
    async with open_db(engine) as db:
        await db.record_arena_test_data_generation(seed.judgment_id, TEST_ATTEMPT_TOKEN, 5)
        # The reaper hands the still-running judgment to another attempt.
        await db.set_arena_judgment_dispatched(seed.judgment_id, "worker-new", replacement)

    async def generation() -> int | None:
        session.expire_all()
        judgment = await session.get(ArenaSubmissionJudgment, seed.judgment_id)
        assert judgment is not None and judgment.status == JudgmentStatus.DISPATCHED.value
        return judgment.test_data_generation

    assert await generation() is None, "a replacement never inherits the previous attempt's generation"
    async with open_db(engine) as db:
        await db.record_arena_test_data_generation(seed.judgment_id, replacement, 7)
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_arena_test_data_generation(seed.judgment_id, TEST_ATTEMPT_TOKEN, 5)
        with pytest.raises(JudgmentOwnershipLost):
            await db.set_arena_judgment_judging(seed.judgment_id, TEST_ATTEMPT_TOKEN)
    assert await generation() == 7
