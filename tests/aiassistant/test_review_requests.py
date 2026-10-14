#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Review-request behaviour of the aiassistant worker (issue #298, RF-03 to RF-08)."""

from __future__ import annotations

import logging
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import openai
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from aiassistant import batch_flusher, worker
from aiassistant.db.request_queries import adopt_legacy_request, get_request, resolve_request
from aiassistant.request_lifecycle import fail_request
from aiassistant.reviewer import ReviewResult
from shared.db_schema import (
    arena_ai_batch_jobs,
    arena_ai_credit_transactions,
    arena_ai_review_requests,
    arena_notifications,
    arena_submission_ai_reviews,
    arena_submissions,
    arena_user_ai_credits,
)
from tests.aiassistant.test_worker import _seed_review_submission

_LOG = logging.getLogger("test-review-requests")
_USER = "arena-user-ai-1"


def _db(engine: object) -> AsyncEngine:
    return engine  # type: ignore[return-value]


async def _seed_request(
    engine: object,
    submission_id: str,
    *,
    mode: str = "online",
    key_source: str = "platform",
    credits: int = 2,
    balance: int = 0,
    status: str = "pending",
    processing_attempts: int = 0,
    batch_send_attempts: int = 0,
    adopted_legacy: bool = False,
    user_id: str = _USER,
) -> str:
    """Insert a request, its consumption row and the balance left after the debit."""
    request_id = str(uuid.uuid4())
    async with _db(engine).begin() as conn:
        exists = await conn.scalar(
            sa.select(arena_user_ai_credits.c.user_id).where(arena_user_ai_credits.c.user_id == user_id)
        )
        if exists is None:
            await conn.execute(arena_user_ai_credits.insert().values(user_id=user_id, ai_backend_credits=balance))
        await conn.execute(
            arena_ai_review_requests.insert().values(
                id=request_id,
                submission_id=submission_id,
                user_id=user_id,
                mode=mode,
                key_source=key_source,
                credits_charged=credits,
                status=status,
                processing_attempts=processing_attempts,
                batch_send_attempts=batch_send_attempts,
                adopted_legacy=adopted_legacy,
            )
        )
        if credits:
            await conn.execute(
                arena_ai_credit_transactions.insert().values(
                    id=str(uuid.uuid4()),
                    user_id=user_id,
                    amount=-credits,
                    balance_after=balance,
                    transaction_type="consumption",
                    submission_id=submission_id,
                    request_id=request_id,
                )
            )
    return request_id


async def _request(engine: object, request_id: str) -> dict:  # type: ignore[type-arg]
    async with _db(engine).connect() as conn:
        row = (
            (await conn.execute(sa.select(arena_ai_review_requests).where(arena_ai_review_requests.c.id == request_id)))
            .mappings()
            .one()
        )
    return dict(row)


async def _refunds(engine: object, user_id: str = _USER) -> list[dict]:  # type: ignore[type-arg]
    async with _db(engine).connect() as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(arena_ai_credit_transactions).where(
                        arena_ai_credit_transactions.c.user_id == user_id,
                        arena_ai_credit_transactions.c.transaction_type == "refund",
                    )
                )
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


async def _balance(engine: object, user_id: str = _USER) -> int:
    async with _db(engine).connect() as conn:
        return int(
            await conn.scalar(
                sa.select(arena_user_ai_credits.c.ai_backend_credits).where(arena_user_ai_credits.c.user_id == user_id)
            )
        )


async def _flag(engine: object, submission_id: str) -> bool:
    async with _db(engine).connect() as conn:
        return bool(
            await conn.scalar(
                sa.select(arena_submissions.c.submit_to_ai).where(arena_submissions.c.id == submission_id)
            )
        )


async def _review(engine: object, submission_id: str) -> dict | None:  # type: ignore[type-arg]
    async with _db(engine).connect() as conn:
        row = (
            (
                await conn.execute(
                    sa.select(arena_submission_ai_reviews).where(
                        arena_submission_ai_reviews.c.submission_id == submission_id
                    )
                )
            )
            .mappings()
            .first()
        )
    return dict(row) if row is not None else None


async def _batch_rows(engine: object, submission_id: str) -> list[dict]:  # type: ignore[type-arg]
    async with _db(engine).connect() as conn:
        rows = (
            (
                await conn.execute(
                    sa.select(arena_ai_batch_jobs).where(arena_ai_batch_jobs.c.submission_id == submission_id)
                )
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


async def _notification_count(engine: object) -> int:
    async with _db(engine).connect() as conn:
        return int(await conn.scalar(sa.select(sa.func.count()).select_from(arena_notifications)))


def _bad_request() -> openai.BadRequestError:
    response = httpx.Response(400, request=httpx.Request("POST", "https://api.openai.com/v1/responses"))
    return openai.BadRequestError("rejected", response=response, body=None)


def _connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com/v1/responses"))


async def _run(
    engine: object, submission_id: str, request_id: str, call_ai_review: AsyncMock, **patches: object
) -> None:
    with (
        patch.object(worker, "call_ai_review", call_ai_review),
        patch.object(worker, "complete_arena_ai_review_job", AsyncMock()),
        patch.object(worker, "get_user_api_key", AsyncMock(return_value=patches.get("user_key"))),
    ):
        await worker._process_job(submission_id, engine, object(), request_id=request_id)  # type: ignore[arg-type]


_REVIEW = ReviewResult(
    response_text="Immediate feedback.", input_tokens=100, output_tokens=50, total_cost=0.001, used_platform_key=True
)


@pytest.mark.asyncio
async def test_immediate_platform_request_completes_without_batch_row(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-03: platform + online takes the synchronous path with online prices, no batch row."""
    sid = await _seed_review_submission(engine)
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", "sk-platform")
    request_id = await _seed_request(engine, sid, mode="online", credits=2)
    call = AsyncMock(return_value=_REVIEW)

    await _run(engine, sid, request_id, call)

    review = await _review(engine, sid)
    assert review is not None
    assert review["used_platform_key"] is True
    assert review["ai_response"] == "Immediate feedback."
    kwargs = call.await_args.kwargs
    assert kwargs["api_key"] == "sk-platform"
    assert kwargs["is_platform_key"] is True
    assert kwargs["input_price"] == worker.settings.OPENAI_INPUT_TOKEN_PRICE
    assert await _batch_rows(engine, sid) == []
    assert (await _request(engine, request_id))["status"] == "completed"
    assert await _flag(engine, sid) is False
    assert await _refunds(engine) == []

    # Reprocessing the terminal request makes no new call and charges nothing.
    await _run(engine, sid, request_id, call)
    assert call.await_count == 1


@pytest.mark.asyncio
async def test_terminal_openai_error_refunds_the_charge_exactly_once(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-04: debit and refund of the request sum to zero; a duplicate failure does nothing."""
    sid = await _seed_review_submission(engine)
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", "sk-platform")
    request_id = await _seed_request(engine, sid, mode="online", credits=2, balance=3)
    call = AsyncMock(side_effect=_bad_request())

    await _run(engine, sid, request_id, call)

    request = await _request(engine, request_id)
    assert request["status"] == "failed"
    refunds = await _refunds(engine)
    assert [(r["amount"], r["request_id"]) for r in refunds] == [(2, request_id)]
    assert await _balance(engine) == 5
    assert await _flag(engine, sid) is False
    notified = await _notification_count(engine)
    assert notified == 1

    async with _db(engine).begin() as conn:
        again = await fail_request(conn, sid, request_id=request_id, reason="duplicate")
    assert again is None
    await _run(engine, sid, request_id, call)
    assert len(await _refunds(engine)) == 1
    assert await _balance(engine) == 5
    assert await _notification_count(engine) == notified


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "online"])
async def test_missing_platform_key_fails_with_refund(
    engine: object, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """RF-08: no platform key is a terminal failure with refund, for both modes."""
    sid = await _seed_review_submission(engine)
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", None)
    request_id = await _seed_request(engine, sid, mode=mode, credits=2 if mode == "online" else 1, balance=0)
    call = AsyncMock()

    await _run(engine, sid, request_id, call)

    assert (await _request(engine, request_id))["status"] == "failed"
    assert await _balance(engine) == (2 if mode == "online" else 1)
    assert await _flag(engine, sid) is False
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_removed_personal_key_fails_without_refund(engine: object) -> None:
    """RF-08: a personal key removed after the request ends it, charging and refunding nothing."""
    sid = await _seed_review_submission(engine)
    request_id = await _seed_request(engine, sid, mode="online", key_source="user", credits=0)
    call = AsyncMock()

    await _run(engine, sid, request_id, call, user_key=None)

    assert (await _request(engine, request_id))["status"] == "failed"
    assert await _refunds(engine) == []
    assert await _flag(engine, sid) is False
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_attempt_budget_allows_four_attempts_then_fails(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-08: 1 + 3 attempts; the fourth may succeed, a fifth is never started."""
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", "sk-platform")
    assert worker.settings.AI_MAX_REQUEUE_COUNT == 3

    # Recoverable error on attempts 1..3 leaves the request pending (job stays inflight).
    sid = await _seed_review_submission(engine)
    request_id = await _seed_request(engine, sid, mode="online", credits=2, balance=0)
    failing = AsyncMock(side_effect=_connection_error())
    for expected in (1, 2, 3):
        with pytest.raises(openai.APIConnectionError):
            await _run(engine, sid, request_id, failing)
        assert (await _request(engine, request_id))["processing_attempts"] == expected
        assert (await _request(engine, request_id))["status"] == "pending"

    # The fourth attempt may still succeed...
    await _run(engine, sid, request_id, AsyncMock(return_value=_REVIEW))
    assert (await _request(engine, request_id))["status"] == "completed"


@pytest.mark.asyncio
async def test_recoverable_failure_on_last_attempt_fails_with_refund(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-08: a recoverable failure on the fourth attempt ends the request; no fifth is started."""
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", "sk-platform")
    sid = await _seed_review_submission(engine)
    request_id = await _seed_request(engine, sid, mode="online", credits=2, balance=0, processing_attempts=3)
    failing = AsyncMock(side_effect=_connection_error())

    await _run(engine, sid, request_id, failing)

    request = await _request(engine, request_id)
    assert request["status"] == "failed"
    assert request["processing_attempts"] == 4
    assert await _balance(engine) == 2
    assert failing.await_count == 1


@pytest.mark.asyncio
async def test_exhausted_budget_after_lost_valkey_state_fails_with_refund(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-08: with every Valkey key gone, a spent budget still ends the request, no OpenAI call."""
    monkeypatch.setattr(worker.settings, "OPENAI_API_KEY", "sk-platform")
    sid = await _seed_review_submission(engine)
    request_id = await _seed_request(engine, sid, mode="online", credits=2, processing_attempts=4)
    call = AsyncMock()

    await _run(engine, sid, request_id, call)

    assert (await _request(engine, request_id))["status"] == "failed"
    assert await _balance(engine) == 2
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_adoption_is_single_links_consumption_and_never_debits(engine: object) -> None:
    """RF-05: a legacy flagged submission is adopted once; the original consumption is linked."""
    sid = await _seed_review_submission(engine)
    async with _db(engine).begin() as conn:
        await conn.execute(arena_user_ai_credits.insert().values(user_id=_USER, ai_backend_credits=4))
        tx_id = str(uuid.uuid4())
        await conn.execute(
            arena_ai_credit_transactions.insert().values(
                id=tx_id,
                user_id=_USER,
                amount=-1,
                balance_after=4,
                transaction_type="consumption",
                submission_id=sid,
            )
        )

    async with _db(engine).begin() as conn:
        first = await adopt_legacy_request(conn, sid, use_platform_key=True)
    async with _db(engine).begin() as conn:
        second = await adopt_legacy_request(conn, sid, use_platform_key=True)

    assert first is not None and second is not None
    assert first.id == second.id
    assert (first.mode, first.key_source, first.credits_charged, first.adopted_legacy) == ("batch", "platform", 1, True)
    async with _db(engine).connect() as conn:
        linked = await conn.scalar(
            sa.select(arena_ai_credit_transactions.c.request_id).where(arena_ai_credit_transactions.c.id == tx_id)
        )
        count = await conn.scalar(sa.select(sa.func.count()).select_from(arena_ai_credit_transactions))
    assert linked == first.id
    assert count == 1
    assert await _balance(engine) == 4

    # A failure now refunds the linked charge once.
    async with _db(engine).begin() as conn:
        await fail_request(conn, sid, request_id=None, reason="x", use_platform_key_hint=True)
    async with _db(engine).begin() as conn:
        assert await fail_request(conn, sid, request_id=None, reason="x", use_platform_key_hint=True) is None
    assert await _balance(engine) == 5
    assert len(await _refunds(engine)) == 1


@pytest.mark.asyncio
async def test_legacy_event_never_binds_a_current_request(engine: object) -> None:
    """RF-05: an event without a request id cannot be associated with a new-style request."""
    sid = await _seed_review_submission(engine)
    request_id = await _seed_request(engine, sid, mode="batch", credits=1, adopted_legacy=False)

    async with _db(engine).begin() as conn:
        assert await resolve_request(conn, sid, request_id=None, use_platform_key=True) is None
        assert (await get_request(conn, request_id)) is not None


@pytest.mark.asyncio
async def test_late_event_of_old_request_does_not_touch_the_new_one(engine: object) -> None:
    """RF-04: request A fails; B is created; a delayed failure of A leaves B and its credits alone."""
    sid = await _seed_review_submission(engine)
    a = await _seed_request(engine, sid, mode="online", credits=2, balance=0)
    async with _db(engine).begin() as conn:
        assert await fail_request(conn, sid, request_id=a, reason="first") is not None
    async with _db(engine).begin() as conn:
        await conn.execute(arena_submissions.update().where(arena_submissions.c.id == sid).values(submit_to_ai=True))
    b = await _seed_request(engine, sid, mode="batch", credits=1, balance=2)

    async with _db(engine).begin() as conn:
        assert await fail_request(conn, sid, request_id=a, reason="late") is None

    assert (await _request(engine, b))["status"] == "pending"
    assert await _flag(engine, sid) is True
    assert len(await _refunds(engine)) == 1


@pytest.mark.asyncio
async def test_flusher_fails_staged_request_when_platform_key_missing(
    engine: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RF-08: a staged request with no platform key ends in failure with refund and a terminal row."""
    sid = await _seed_review_submission(engine)
    monkeypatch.setattr(batch_flusher.settings, "OPENAI_API_KEY", None)
    request_id = await _seed_request(engine, sid, mode="batch", credits=1, balance=0)
    async with _db(engine).begin() as conn:
        await conn.execute(
            arena_ai_batch_jobs.insert().values(
                id=str(uuid.uuid4()), submission_id=sid, request_id=request_id, local_status="staged"
            )
        )

    await batch_flusher._flush_cycle(_db(engine), _LOG)

    assert (await _request(engine, request_id))["status"] == "failed"
    assert await _balance(engine) == 1
    rows = await _batch_rows(engine, sid)
    assert [r["local_status"] for r in rows] == ["failed"]


@pytest.mark.asyncio
async def test_flusher_send_budget_is_durable_and_separate(engine: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """RF-08: recoverable send failures keep the row staged until 1 + 3 attempts are spent."""
    sid = await _seed_review_submission(engine)
    monkeypatch.setattr(batch_flusher.settings, "OPENAI_API_KEY", "sk-platform")
    request_id = await _seed_request(engine, sid, mode="batch", credits=1, balance=0, processing_attempts=1)
    async with _db(engine).begin() as conn:
        await conn.execute(
            arena_ai_batch_jobs.insert().values(
                id=str(uuid.uuid4()), submission_id=sid, request_id=request_id, local_status="staged"
            )
        )
    submit = AsyncMock(side_effect=_connection_error())

    with patch.object(batch_flusher, "submit_windowed_batch", submit):
        for expected in (1, 2, 3):
            await batch_flusher._flush_cycle(_db(engine), _LOG)
            request = await _request(engine, request_id)
            assert request["batch_send_attempts"] == expected
            assert request["processing_attempts"] == 1  # the dequeue counter is untouched
            assert request["status"] == "pending"
        # The fourth (last) attempt ends the request in the same cycle: no extra window.
        await batch_flusher._flush_cycle(_db(engine), _LOG)
        await batch_flusher._flush_cycle(_db(engine), _LOG)  # nothing left to send

    assert submit.await_count == 4
    request = await _request(engine, request_id)
    assert request["status"] == "failed"
    assert request["batch_send_attempts"] == 4
    assert await _balance(engine) == 1
    assert len(await _refunds(engine)) == 1
