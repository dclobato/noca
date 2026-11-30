#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Durable attempt budget, retry window and operator hold of Web judgments."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from autojudge.db import open_db
from autojudge.types import JobNotDispatchable, JudgmentOwnershipLost, QueueEntry
from shared.db_schema import submission_judgment_audit, submission_judgments
from shared.enumerations import JudgmentStatus, Verdict

_MAX_REQUEUES = 2


async def _row(engine: AsyncEngine, judgment_id: str) -> Any:
    async with async_sessionmaker(engine)() as reader:
        return (
            (await reader.execute(select(submission_judgments).where(submission_judgments.c.id == judgment_id)))
            .mappings()
            .one()
        )


async def _audit_events(engine: AsyncEngine, judgment_id: str) -> list[Any]:
    async with async_sessionmaker(engine)() as reader:
        return list(
            (
                await reader.execute(
                    select(submission_judgment_audit)
                    .where(submission_judgment_audit.c.judgment_id == judgment_id)
                    .order_by(submission_judgment_audit.c.created_at)
                )
            )
            .mappings()
            .all()
        )


async def _claim(engine: AsyncEngine, judgment_id: str, token: str, max_requeues: int = _MAX_REQUEUES) -> None:
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker-a", token, max_requeues=max_requeues)


async def _fail(engine: AsyncEngine, judgment_id: str, token: str, *, delay: float = 600) -> str:
    async with open_db(engine) as db:
        return await db.record_operational_failure(
            judgment_id,
            attempt_token=token,
            reason="pool_exhausted",
            max_requeues=_MAX_REQUEUES,
            retry_delay_seconds=delay,
        )


async def _release_window(engine: AsyncEngine, judgment_id: str) -> None:
    """Pretend the retry delay elapsed."""
    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(retry_not_before=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_every_claim_spends_budget_and_a_claim_beyond_n_plus_one_is_refused(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """``N`` retries allow ``N + 1`` claims. The refused extra claim changes nothing."""
    judgment_id = seed_data["judgment"].id
    await session.close()

    for attempt in range(1, _MAX_REQUEUES + 2):
        await _claim(engine, judgment_id, f"token-{attempt}")
        assert (await _row(engine, judgment_id))["operational_attempt_count"] == attempt

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-extra")

    row = await _row(engine, judgment_id)
    assert row["operational_attempt_count"] == _MAX_REQUEUES + 1
    assert (row["held_at"], row["attempt_token"]) == (None, f"token-{_MAX_REQUEUES + 1}")


async def test_redispatch_clears_test_data_generation_and_revokes_the_old_writer(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Only the active attempt may stamp the generation of its loaded snapshot."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "first-claim")
    async with open_db(engine) as db:
        await db.record_contest_test_data_generation(judgment_id, "first-claim", 5)
    assert (await _row(engine, judgment_id))["test_data_generation"] == 5

    await _claim(engine, judgment_id, "replacement-claim")
    assert (await _row(engine, judgment_id))["test_data_generation"] is None
    async with open_db(engine) as db:
        await db.record_contest_test_data_generation(judgment_id, "replacement-claim", 7)
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_contest_test_data_generation(judgment_id, "first-claim", 5)
        await db.set_judgment_done(judgment_id, Verdict.AC, autojudge_only=False, attempt_token="replacement-claim")
        with pytest.raises(JudgmentOwnershipLost):
            await db.record_contest_test_data_generation(judgment_id, "replacement-claim", 8)
    assert (await _row(engine, judgment_id))["test_data_generation"] == 7


async def test_a_refused_claim_never_revokes_the_last_healthy_attempt(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Queue state was lost and rebuilt while the last authorized attempt still runs: it must finish."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    for attempt in range(1, _MAX_REQUEUES + 2):
        await _claim(engine, judgment_id, f"token-{attempt}")
    last = f"token-{_MAX_REQUEUES + 1}"
    async with open_db(engine) as db:
        await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=last, queue_entry=QueueEntry()
        )

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-rebuilt")

    async with open_db(engine) as db:
        await db.set_judgment_judging(judgment_id, last)
        await db.set_judgment_done(judgment_id, verdict=Verdict.AC, autojudge_only=False, attempt_token=last)
    row = await _row(engine, judgment_id)
    assert (row["status"], row["held_at"]) == (JudgmentStatus.DONE, None)


async def test_a_retry_after_a_failure_is_a_healthy_attempt_a_refused_claim_cannot_revoke(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Failure, wait, retry, then an excess claim: the failure's deadline must not outlive its claim."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1", max_requeues=1)
    assert await _fail(engine, judgment_id, "token-1") == "retry"
    await _release_window(engine, judgment_id)
    await _claim(engine, judgment_id, "token-2", max_requeues=1)

    row = await _row(engine, judgment_id)
    assert (row["retry_not_before"], row["last_operational_reason"]) == (None, "pool_exhausted")
    async with open_db(engine) as db:
        await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token="token-2", queue_entry=QueueEntry()
        )

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-rebuilt", max_requeues=1)

    row = await _row(engine, judgment_id)
    assert (row["held_at"], row["attempt_token"]) == (None, "token-2")
    async with open_db(engine) as db:
        await db.set_judgment_judging(judgment_id, "token-2")
        await db.set_judgment_done(judgment_id, verdict=Verdict.AC, autojudge_only=False, attempt_token="token-2")
    assert (await _row(engine, judgment_id))["status"] == JudgmentStatus.DONE


async def test_a_refused_claim_holds_once_the_last_attempt_recorded_its_failure(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """The ceiling was lowered after a failure was recorded: that attempt ended, so the hold is proven."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1", max_requeues=5)
    await _claim(engine, judgment_id, "token-2", max_requeues=5)
    assert await _fail(engine, judgment_id, "token-2") == "retry"
    await _release_window(engine, judgment_id)

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-3", max_requeues=1)

    row = await _row(engine, judgment_id)
    assert (row["hold_reason"], row["attempt_token"]) == ("retry_exhausted", None)
    [hold] = [event for event in await _audit_events(engine, judgment_id) if event["event_type"] == "OPERATIONAL_HOLD"]
    assert hold["to_status"] == JudgmentStatus.DISPATCHED


async def test_a_refused_claim_holds_once_the_last_dispatch_was_closed(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """An attempt whose recorded dispatch ended without a verdict is not running any more."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    for attempt in range(1, _MAX_REQUEUES + 2):
        await _claim(engine, judgment_id, f"token-{attempt}")
    last = f"token-{_MAX_REQUEUES + 1}"
    async with open_db(engine) as db:
        await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token=last, queue_entry=QueueEntry()
        )
        await db.close_judge_dispatch(last, "ownership_lost")

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-rebuilt")

    assert (await _row(engine, judgment_id))["held_at"] is not None


async def test_a_captured_failure_waits_the_delay_measured_from_the_failure(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """A retry is not claimable inside the window, keeps the token, and is claimable after it."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1")

    before = datetime.now(UTC)
    assert await _fail(engine, judgment_id, "token-1", delay=600) == "retry"

    row = await _row(engine, judgment_id)
    assert row["last_operational_reason"] == "pool_exhausted"
    assert row["attempt_token"] == "token-1"
    assert row["held_at"] is None
    assert timedelta(seconds=599) <= row["retry_not_before"].replace(tzinfo=UTC) - before <= timedelta(seconds=602)

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-2")
    assert (await _row(engine, judgment_id))["operational_attempt_count"] == 1

    await _release_window(engine, judgment_id)
    await _claim(engine, judgment_id, "token-2")
    row = await _row(engine, judgment_id)
    assert (row["operational_attempt_count"], row["attempt_token"]) == (2, "token-2")


async def test_a_reaper_requeued_abandoned_attempt_is_immediately_eligible(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """An abandoned attempt records no failure, so there is no delay to wait out a second time."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1")

    assert (await _row(engine, judgment_id))["retry_not_before"] is None
    await _claim(engine, judgment_id, "token-2")

    assert (await _row(engine, judgment_id))["operational_attempt_count"] == 2


async def test_the_failure_that_spends_the_last_attempt_holds_the_judgment(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """The hold clears the claim, records the reason, and writes an audit row carrying ``to_status``."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    for attempt in range(1, _MAX_REQUEUES + 2):
        await _claim(engine, judgment_id, f"token-{attempt}")

    assert await _fail(engine, judgment_id, f"token-{_MAX_REQUEUES + 1}") == "held"

    row = await _row(engine, judgment_id)
    assert row["held_at"] is not None
    assert (row["hold_reason"], row["last_operational_reason"]) == ("retry_exhausted", "pool_exhausted")
    assert (row["retry_not_before"], row["attempt_token"], row["worker_id"]) == (None, None, None)
    [hold] = [event for event in await _audit_events(engine, judgment_id) if event["event_type"] == "OPERATIONAL_HOLD"]
    assert (hold["from_status"], hold["to_status"]) == (JudgmentStatus.DISPATCHED, JudgmentStatus.DISPATCHED)

    async with open_db(engine) as db:
        with pytest.raises(JobNotDispatchable):
            await db.get_submission_for_judging(judgment_id)


async def test_a_failure_from_a_superseded_attempt_is_not_recorded(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Only the attempt holding the claim may spend or extend the budget."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-old")
    await _claim(engine, judgment_id, "token-new")

    with pytest.raises(JudgmentOwnershipLost):
        await _fail(engine, judgment_id, "token-old")

    assert (await _row(engine, judgment_id))["last_operational_reason"] is None


async def test_a_zombie_attempt_cannot_overwrite_a_hold_with_failed(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """A hold clears the token, which the FAILED writer would otherwise accept; ``held_at`` fences it."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1")
    async with open_db(engine) as db:
        assert await db.hold_exhausted_judgment(judgment_id, expected_attempt_token="token-1")

    async with open_db(engine) as db:
        await db.set_judgment_failed(judgment_id, "zombie", attempt_token="token-1")
        await db.set_judgment_failed(judgment_id, "zombie without a claim")

    row = await _row(engine, judgment_id)
    assert row["status"] == JudgmentStatus.DISPATCHED
    assert row["held_at"] is not None
    assert row["error_message"] is None


async def test_hold_after_reaper_exhaustion_respects_the_dropped_claim(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """The reaper's hold applies to the dropped attempt only, never to a newer owner."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-new")

    async with open_db(engine) as db:
        assert not await db.hold_exhausted_judgment(judgment_id, expected_attempt_token="token-dropped")
    assert (await _row(engine, judgment_id))["held_at"] is None

    async with open_db(engine) as db:
        assert await db.hold_exhausted_judgment(judgment_id, expected_attempt_token="token-new")
        assert not await db.hold_exhausted_judgment(judgment_id, expected_attempt_token="token-new")
    assert (await _row(engine, judgment_id))["hold_reason"] == "retry_exhausted"


async def test_hold_never_touches_a_terminal_judgment(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """A judgment that finished meanwhile keeps its verdict and gets no hold."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(status=JudgmentStatus.DONE)
        )

    async with open_db(engine) as db:
        assert not await db.hold_exhausted_judgment(judgment_id, expected_attempt_token=None)
    assert (await _row(engine, judgment_id))["held_at"] is None


async def test_lowering_the_ceiling_blocks_the_next_claim_but_not_an_authorized_attempt(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """The ceiling is read at claim time: an attempt already authorized keeps its token and finishes."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "token-1", max_requeues=5)
    await _claim(engine, judgment_id, "token-2", max_requeues=5)
    async with open_db(engine) as db:
        await db.open_judge_dispatch(
            domain="contest", owner_id=judgment_id, attempt_token="token-2", queue_entry=QueueEntry()
        )
        await db.set_judgment_judging(judgment_id, "token-2")

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "token-3", max_requeues=1)

    row = await _row(engine, judgment_id)
    assert (row["status"], row["held_at"], row["attempt_token"]) == (JudgmentStatus.JUDGING, None, "token-2")
    async with open_db(engine) as db:
        await db.set_judgment_done(judgment_id, verdict=Verdict.AC, autojudge_only=False, attempt_token="token-2")
    assert (await _row(engine, judgment_id))["status"] == JudgmentStatus.DONE


async def test_concurrent_claims_keep_the_budget_monotonic(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Claims are serialised by the UPDATE: no lost increment, never more than ``N + 1`` authorized."""
    import asyncio

    judgment_id = seed_data["judgment"].id
    await session.close()

    outcomes = await asyncio.gather(
        *(_claim(engine, judgment_id, f"token-{index}") for index in range(_MAX_REQUEUES + 3)),
        return_exceptions=True,
    )

    authorized = [outcome for outcome in outcomes if outcome is None]
    assert len(authorized) <= _MAX_REQUEUES + 1
    row = await _row(engine, judgment_id)
    assert row["operational_attempt_count"] == len(authorized)
    assert row["attempt_token"] is None or row["attempt_token"].startswith("token-")


async def test_recoverable_listing_skips_held_and_waiting_judgments_and_flags_rejudges(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Reconciliation rebuilds only what PostgreSQL still permits to run."""
    judgment_id = seed_data["judgment"].id
    submission_id = seed_data["submission"].id
    await session.close()

    async with open_db(engine) as db:
        [job] = await db.list_recoverable_submission_jobs()
    assert (job.payload.judgment_id, job.payload.is_rejudge) == (judgment_id, False)

    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(retry_not_before=datetime.now(UTC) + timedelta(minutes=5))
        )
    async with open_db(engine) as db:
        assert await db.list_recoverable_submission_jobs() == []

    await _release_window(engine, judgment_id)
    async with engine.begin() as connection:
        await connection.execute(
            submission_judgment_audit.insert().values(
                id="audit-rejudge",
                judgment_id=judgment_id,
                submission_id=submission_id,
                event_source="WEB",
                event_type="REJUDGE_REQUESTED",
                created_at=datetime.now(UTC),
            )
        )
    async with open_db(engine) as db:
        [job] = await db.list_recoverable_submission_jobs()
    assert job.payload.is_rejudge is True

    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(held_at=datetime.now(UTC), hold_reason="retry_exhausted")
        )
    async with open_db(engine) as db:
        assert await db.list_recoverable_submission_jobs() == []
