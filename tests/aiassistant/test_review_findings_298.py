#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regression tests for the issue #298 review findings (RF-04, RF-05, RF-06, RF-08).

Late batch events must not end a newer request, the reconciler must recognise an
adopted legacy job, terminal OpenAI errors and the last send attempt end a staged
request at once, and the poller's adoption must persist the batch row link.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from aiassistant import batch_flusher, batch_results, reconciler
from aiassistant.db.batch_queries import get_batch_job_for_submission, update_batch_job_poll
from aiassistant.db.request_queries import adopt_legacy_request
from aiassistant.request_lifecycle import fail_request
from shared.db_schema import arena_ai_batch_jobs, arena_ai_review_requests, arena_submissions
from tests.aiassistant.test_review_requests import (
    _LOG,
    _bad_request,
    _balance,
    _batch_rows,
    _connection_error,
    _flag,
    _notification_count,
    _refunds,
    _request,
    _seed_request,
)
from tests.aiassistant.test_worker import _seed_review_submission


async def stage(engine, sid, rid, *, status="staged", batch_id=None):
    async with engine.begin() as conn:
        await conn.execute(
            arena_ai_batch_jobs.insert().values(
                id=str(uuid.uuid4()),
                submission_id=sid,
                request_id=rid,
                local_status=status,
                openai_batch_id=batch_id,
            )
        )


@pytest.mark.asyncio
async def test_late_batch_failure_cannot_fail_replacement_request(engine):
    sid = await _seed_review_submission(engine)
    a = await _seed_request(engine, sid, mode="batch", credits=1)
    await stage(engine, sid, a, status="submitted", batch_id="batch-A")
    async with engine.begin() as conn:
        await fail_request(conn, sid, request_id=a, reason="expired")
        await conn.execute(arena_ai_batch_jobs.delete().where(arena_ai_batch_jobs.c.submission_id == sid))
        await conn.execute(arena_submissions.update().where(arena_submissions.c.id == sid).values(submit_to_ai=True))
    b = await _seed_request(engine, sid, mode="batch", credits=1)
    await stage(engine, sid, b)
    await batch_results.handle_failed_batch(engine, [sid], "batch-A", "late error A", _LOG)
    assert (await _request(engine, b))["status"] == "pending"


@pytest.mark.asyncio
async def test_reconciler_does_not_duplicate_adopted_inflight_job(engine):
    sid = await _seed_review_submission(engine)
    async with engine.begin() as conn:
        request = await adopt_legacy_request(conn, sid, use_platform_key=False)
        await conn.execute(
            arena_ai_review_requests.update()
            .where(arena_ai_review_requests.c.id == request.id)
            .values(created_at=datetime.now(UTC) - timedelta(minutes=10))
        )
    enqueue = AsyncMock()
    with (
        patch.object(reconciler, "get_ai_review_queued_ids", AsyncMock(return_value={sid})),
        patch.object(reconciler, "enqueue_arena_ai_review_job", enqueue),
    ):
        await reconciler._reconcile_once(engine, object(), _LOG, 120, 100)
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_bad_request_is_terminal_at_once(engine, monkeypatch):
    sid = await _seed_review_submission(engine)
    rid = await _seed_request(engine, sid, mode="batch", credits=1)
    await stage(engine, sid, rid)
    monkeypatch.setattr(batch_flusher.settings, "OPENAI_API_KEY", "sk-test")
    with patch.object(batch_flusher, "submit_windowed_batch", AsyncMock(side_effect=_bad_request())):
        await batch_flusher._flush_cycle(engine, _LOG)
    assert (await _request(engine, rid))["status"] == "failed"


@pytest.mark.asyncio
async def test_fourth_batch_failure_refunds_without_another_window(engine, monkeypatch):
    sid = await _seed_review_submission(engine)
    rid = await _seed_request(engine, sid, mode="batch", credits=1, batch_send_attempts=3)
    await stage(engine, sid, rid)
    monkeypatch.setattr(batch_flusher.settings, "OPENAI_API_KEY", "sk-test")
    with patch.object(batch_flusher, "submit_windowed_batch", AsyncMock(side_effect=_connection_error())):
        await batch_flusher._flush_cycle(engine, _LOG)
    assert (await _request(engine, rid))["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation_step", ["get_problem_data", "get_interactive_context"])
@pytest.mark.parametrize("previous_attempts", [0, 3])
async def test_batch_preparation_failure_respects_attempt_budget(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    preparation_step: str,
    previous_attempts: int,
) -> None:
    """Retry preparation errors while budget remains; refund the last failure immediately and once."""
    submission_id = await _seed_review_submission(engine)
    request_id = await _seed_request(
        engine, submission_id, mode="batch", credits=1, processing_attempts=1, batch_send_attempts=previous_attempts
    )
    await stage(engine, submission_id, request_id)
    monkeypatch.setattr(batch_flusher.settings, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(batch_flusher.settings, "AI_MAX_REQUEUE_COUNT", 3)
    send = AsyncMock()
    with (
        patch.object(batch_flusher, preparation_step, AsyncMock(side_effect=RuntimeError("preparation failed"))),
        patch.object(batch_flusher, "submit_windowed_batch", send),
    ):
        await batch_flusher._flush_cycle(engine, _LOG)
        if previous_attempts == 3:
            await batch_flusher._flush_cycle(engine, _LOG)

    send.assert_not_awaited()
    request = await _request(engine, request_id)
    assert request["batch_send_attempts"] == previous_attempts + 1
    assert request["processing_attempts"] == 1
    terminal = previous_attempts == 3
    assert request["status"] == ("failed" if terminal else "pending")
    assert await _flag(engine, submission_id) is not terminal
    assert await _balance(engine) == int(terminal)
    refunds = await _refunds(engine)
    assert [(refund["request_id"], refund["amount"]) for refund in refunds] == ([(request_id, 1)] if terminal else [])
    assert await _notification_count(engine) == int(terminal)
    assert [row["local_status"] for row in await _batch_rows(engine, submission_id)] == (
        ["failed"] if terminal else ["staged"]
    )


@pytest.mark.asyncio
async def test_legacy_poll_result_persists_batch_request_link(engine):
    sid = await _seed_review_submission(engine)
    await stage(engine, sid, None, status="submitted", batch_id="batch-legacy")
    async with engine.begin() as conn:
        job = await get_batch_job_for_submission(conn, sid)
        await update_batch_job_poll(conn, "batch-legacy", "completed", datetime.now(UTC), "completed")
    record = {
        "custom_id": sid,
        "response": {
            "status_code": 200,
            "body": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "Review text."}]}]},
        },
    }
    await batch_results._store_output_line(engine, record, job, _LOG)
    async with engine.connect() as conn:
        linked = await conn.scalar(
            sa.select(arena_ai_batch_jobs.c.request_id).where(arena_ai_batch_jobs.c.submission_id == sid)
        )
    assert linked is not None
