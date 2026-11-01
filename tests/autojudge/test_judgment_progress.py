#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Durable progress and exhausted-attempt recovery without queue metadata."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from autojudge.config import settings
from autojudge.db import open_db
from autojudge.dispatch import dispatch_job
from autojudge.queue_ops import dequeue_job_id
from autojudge.reconcile import reconcile_queue_state
from autojudge.types import JobNotDispatchable, JudgmentOwnershipLost
from shared.db_schema import submission_judgment_audit, submission_judgments
from shared.enumerations import JudgmentStatus, Verdict
from shared.queue_schema import JobKind


async def _state(engine: AsyncEngine, judgment_id: str) -> Any:
    """Read the committed recovery state independently."""
    async with engine.connect() as connection:
        return (
            (await connection.execute(select(submission_judgments).where(submission_judgments.c.id == judgment_id)))
            .mappings()
            .one()
        )


async def _claim(engine: AsyncEngine, judgment_id: str, token: str) -> None:
    """Claim with a small budget and the production stale-progress fence."""
    async with open_db(engine) as db:
        await db.set_judgment_dispatched(judgment_id, "worker", token, max_requeues=1, stale_after_seconds=600)


async def test_previous_failure_does_not_make_the_last_healthy_retry_look_abandoned(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """A real failed attempt's expired delay is cleared before its healthy retry."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "first")
    async with open_db(engine) as db:
        assert (
            await db.record_operational_failure(
                judgment_id, attempt_token="first", reason="docker", max_requeues=1, retry_delay_seconds=0
            )
            == "retry"
        )
    await _claim(engine, judgment_id, "last")
    assert (await _state(engine, judgment_id))["retry_not_before"] is None

    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "rebuilt")
    async with open_db(engine) as db:
        await db.set_judgment_done(judgment_id, verdict=Verdict.AC, autojudge_only=False, attempt_token="last")
    row = await _state(engine, judgment_id)
    assert (row["held_at"], row["status"]) == (None, JudgmentStatus.DONE)


async def test_missing_queue_and_diagnostics_converge_to_hold_after_progress_expires(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Neither Valkey nor a diagnostic dispatch is required to recover a dead last attempt."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "first")
    await _claim(engine, judgment_id, "last")
    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "rebuilt-recent")
    assert (await _state(engine, judgment_id))["held_at"] is None

    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(last_progress_at=datetime.now(UTC) - timedelta(minutes=11))
        )
    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "rebuilt-stale")
    row = await _state(engine, judgment_id)
    assert (row["hold_reason"], row["attempt_token"], row["operational_attempt_count"]) == ("retry_exhausted", None, 2)
    assert row["held_at"] is not None
    async with open_db(engine) as db:
        assert await db.list_recoverable_submission_jobs() == []
        with pytest.raises(JudgmentOwnershipLost):
            await db.refresh_judgment_progress(judgment_id, "last")
    async with engine.connect() as connection:
        holds = (
            (
                await connection.execute(
                    select(submission_judgment_audit).where(
                        submission_judgment_audit.c.judgment_id == judgment_id,
                        submission_judgment_audit.c.event_type == "OPERATIONAL_HOLD",
                    )
                )
            )
            .mappings()
            .all()
        )
    assert len(holds) == 1


async def test_new_case_checkpoint_protects_execution_even_without_recent_diagnostics(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """The start checkpoint protects a running case before it writes completion diagnostics."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "first")
    await _claim(engine, judgment_id, "last")
    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(last_progress_at=datetime.now(UTC) - timedelta(hours=1))
        )
    async with open_db(engine) as db:
        await db.refresh_judgment_progress(judgment_id, "last")
    with pytest.raises(JobNotDispatchable):
        await _claim(engine, judgment_id, "rebuilt")
    row = await _state(engine, judgment_id)
    assert (row["held_at"], row["attempt_token"]) == (None, "last")
    async with open_db(engine) as db:
        with pytest.raises(JudgmentOwnershipLost):
            await db.refresh_judgment_progress(judgment_id, "first")
    assert (await _state(engine, judgment_id))["last_progress_at"] == row["last_progress_at"]


async def test_absent_checkpoint_gets_a_full_grace_period(
    engine: AsyncEngine, session: AsyncSession, seed_data: dict[str, Any]
) -> None:
    """Missing evidence initializes once from database time, never from an old start timestamp."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    await _claim(engine, judgment_id, "first")
    await _claim(engine, judgment_id, "last")
    async with engine.begin() as connection:
        await connection.execute(
            update(submission_judgments)
            .where(submission_judgments.c.id == judgment_id)
            .values(last_progress_at=None, started_at=datetime.now(UTC) - timedelta(days=1))
        )
    for token in ("rebuilt-one", "rebuilt-two"):
        with pytest.raises(JobNotDispatchable):
            await _claim(engine, judgment_id, token)
    row = await _state(engine, judgment_id)
    assert row["last_progress_at"] is not None
    assert row["held_at"] is None


async def test_reconciliation_after_total_queue_loss_converges_to_hold(
    engine: AsyncEngine,
    session: AsyncSession,
    seed_data: dict[str, Any],
    valkey_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebuild, refuse a fresh exhausted attempt, then hold it once durable progress expires."""
    judgment_id = seed_data["judgment"].id
    await session.close()
    monkeypatch.setattr(settings, "REAPER_MAX_REQUEUE_COUNT", 1)
    await _claim(engine, judgment_id, "first")
    await _claim(engine, judgment_id, "last")
    # No queue keys or dispatch diagnostics survived the worker's crash.
    for stale in (False, True):
        if stale:
            async with engine.begin() as connection:
                await connection.execute(
                    update(submission_judgments)
                    .where(submission_judgments.c.id == judgment_id)
                    .values(last_progress_at=datetime.now(UTC) - timedelta(hours=1))
                )
        async with open_db(engine) as db:
            await reconcile_queue_state(db, valkey_client, phase="Periodic")
            assert await dequeue_job_id(valkey_client) == judgment_id
            await dispatch_job(
                job_id=judgment_id,
                job_kind=JobKind.SUBMISSION,
                db=db,
                valkey=valkey_client,
                pool_manager=AsyncMock(),
                language_registry={},
                docker_client=AsyncMock(),
                executor=AsyncMock(),
                wid="recovery-worker",
            )
        row = await _state(engine, judgment_id)
        assert (row["held_at"] is not None) == stale
        assert row["operational_attempt_count"] == 2
        assert await valkey_client.hgetall(f"{settings.queue_job_hash_prefix}:{judgment_id}") == {}

    async with open_db(engine) as db:
        await reconcile_queue_state(db, valkey_client, phase="Periodic")
    assert await dequeue_job_id(valkey_client) is None
