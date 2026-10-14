#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The AI-review request workflow behind ``POST /submissions/{id}/request-ai-review``.

Three decisions live here rather than in the route, and each is deliberate
(issue #298 adds a fourth: **the request is a database record** -- it freezes the
delivery mode, the key origin and the credits charged, and recovery, refunds and
history read it instead of the user profile):

- **A repeat request never re-enqueues.** Once ``submit_to_ai`` is set, the
  answer is :attr:`AIReviewRequestOutcome.PENDING` and nothing is pushed. The
  route used to "self-heal" a job lost after commit by enqueueing again on
  every call -- with no dedupe on ``ai:queue:pending`` that was a free way to
  push thousands of duplicate jobs, each costing an OpenAI call when dequeued,
  and it re-derived ``use_platform_key`` from the user's *current* key rather
  than the frozen one. Recovery of a genuinely lost job belongs to the
  ``aiassistant`` reconciler alone: it applies the complete predicate (flagged,
  no review row, no active batch job, absent from pending and inflight, past a
  grace window) and freezes the key mode from the database.
- **The first request is serialized on the submission row, behind the owner's.**
  The requester's account is locked first and the submission row is then read
  ``SELECT ... FOR UPDATE`` before its state is judged or a credit consumed, so
  two overlapping first requests cannot both pass the ``submit_to_ai=False``
  check: the second blocks, then sees the flag and takes the pending path. The
  account lock is not incidental -- ``shared.services.arena_account_lifecycle``
  requires users to be locked before submissions, and account deletion and every
  aiassistant writer follow it, so taking the submission first would deadlock
  against them. Both locks are PostgreSQL row locks, global across replicas, and
  no-ops on SQLite. No Valkey ``SET NX`` guard is layered on top -- it would be a
  weaker, fail-open, TTL-scoped copy of a control the database already provides.
- **Requests are capped per user, not per IP**, through the shared keyed
  fixed window (bucket ``arena:ai-review``), counted before any lookup so a
  flood does no database work. ``arena/services/rate_limit_service.py`` counts
  ``arena_submissions`` rows and cannot express this budget.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from fastapi import Request
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.models.arena_users import ArenaUser
from arena.services.user_ai_credit_service import consume_ai_credit
from shared.db_schema.arena import (
    arena_ai_review_requests,
    arena_submission_ai_reviews,
    arena_submissions,
    arena_user_ai_credits,
)
from shared.enumerations import (
    ArenaAIKeySource,
    ArenaAIRequestOrigin,
    ArenaAIRequestStatus,
    ArenaAIReviewMode,
)
from shared.queue_schema import ArenaAIReviewJob
from shared.services.arena_account_lifecycle import lock_arena_user
from shared.services.request_rate_limit import (
    InMemoryRateLimiter,
    RateLimitPolicy,
    check_rate_limit,
)
from shared.services.valkey_service import enqueue_arena_ai_review_job

__all__ = [
    "AI_REVIEW_RATE_LIMIT_BUCKET",
    "AI_REVIEW_RATE_LIMITER",
    "AIReviewRequestOutcome",
    "ai_review_modal_context",
    "ai_review_request_verdict",
    "create_review_request",
    "credits_for_mode",
    "normalize_review_mode",
    "request_ai_review",
]

AI_REVIEW_RATE_LIMIT_BUCKET = "arena:ai-review"
AI_REVIEW_RATE_LIMITER = InMemoryRateLimiter()


class AIReviewRequestOutcome(StrEnum):
    """What one request did, for the route to translate into a flash and redirect."""

    NOT_FOUND = "not_found"
    """No such submission, or not owned by the caller."""
    COMPLETED = "completed"
    """A review already exists; nothing to do."""
    PENDING = "pending"
    """Already flagged; the worker (or the reconciler) owns it. Nothing enqueued."""
    INSUFFICIENT_CREDIT = "insufficient_credit"
    """No personal key and no platform credit left; nothing written."""
    ENQUEUED = "enqueued"
    """Flag set, credit consumed when applicable, committed, and one job pushed."""


def _rate_limit_policy() -> RateLimitPolicy:
    """Build the per-user AI review request policy from the current settings."""
    return RateLimitPolicy(
        bucket=AI_REVIEW_RATE_LIMIT_BUCKET,
        max_requests=settings.AI_REVIEW_RATE_LIMIT_MAX_REQUESTS,
        window_seconds=settings.AI_REVIEW_RATE_LIMIT_WINDOW_SECONDS,
        enabled=settings.AI_REVIEW_RATE_LIMIT_ENABLED,
    )


async def ai_review_request_verdict(request: Request, user_id: str) -> tuple[bool, int]:
    """Count one AI review request for ``user_id`` and say whether it may proceed.

    Returns:
        ``(allowed, retry_after_seconds)``.
    """
    return await check_rate_limit(
        request, policy=_rate_limit_policy(), fallback_limiter=AI_REVIEW_RATE_LIMITER, key=user_id
    )


def submission_fields(submission_id: str):  # type: ignore[no-untyped-def]
    """The submission columns both AI-review workflows judge, without a lock.

    Callers must already hold the submission's row lock.
    """
    return select(
        arena_submissions.c.user_id,
        arena_submissions.c.problem_id,
        arena_submissions.c.language_id,
        arena_submissions.c.submit_to_ai,
    ).where(arena_submissions.c.id == submission_id)


def submission_lookup(submission_id: str):  # type: ignore[no-untyped-def]
    """The locked lookup the workflow starts with; exposed so tests can inspect it."""
    return submission_fields(submission_id).with_for_update()


def normalize_review_mode(raw: str | None) -> ArenaAIReviewMode:
    """Map the submitted ``mode`` form value to a known mode; anything unknown is ``batch``.

    The value only *selects* one of the two modes. The price is always decided on
    the server from the mode.
    """
    return ArenaAIReviewMode.ONLINE if raw == ArenaAIReviewMode.ONLINE.value else ArenaAIReviewMode.BATCH


def credits_for_mode(mode: ArenaAIReviewMode) -> int:
    """Credits a platform-key review in ``mode`` costs."""
    return settings.AI_ONLINE_REVIEW_CREDIT_COST if mode is ArenaAIReviewMode.ONLINE else 1


def ai_review_modal_context(balance: int, *, uses_platform_credit: bool) -> dict[str, object]:
    """Server-rendered values for the confirmation modal (RF-01).

    Both options' balances are computed here so the radio switch needs no script.

    Args:
        balance: The viewer's current credit balance.
        uses_platform_credit: ``False`` when the viewer has a personal key.

    Returns:
        Template variables: ``ai_review_*`` for the batch option (unchanged names)
        and ``ai_review_online_*`` for the immediate option.
    """
    batch_allowed = not uses_platform_credit or balance >= 1
    online_cost = settings.AI_ONLINE_REVIEW_CREDIT_COST
    online_allowed = uses_platform_credit and balance >= online_cost
    return {
        "ai_review_current_balance": balance,
        "ai_review_uses_platform_credit": uses_platform_credit,
        "ai_review_request_allowed": batch_allowed,
        "ai_review_projected_balance": balance - 1 if uses_platform_credit and batch_allowed else balance,
        "ai_review_online_cost": online_cost,
        "ai_review_online_allowed": online_allowed,
        "ai_review_online_projected_balance": balance - online_cost if online_allowed else balance,
    }


async def create_review_request(
    session: AsyncSession,
    *,
    submission_id: str,
    user_id: str,
    mode: ArenaAIReviewMode,
    key_source: ArenaAIKeySource,
    credits_charged: int,
    origin: ArenaAIRequestOrigin = ArenaAIRequestOrigin.USER,
) -> str:
    """Insert a pending request row and return its id. The caller holds the locks."""
    request_id = str(uuid.uuid4())
    await session.execute(
        insert(arena_ai_review_requests).values(
            id=request_id,
            submission_id=submission_id,
            user_id=user_id,
            mode=mode.value,
            key_source=key_source.value,
            origin=origin.value,
            credits_charged=credits_charged,
            status=ArenaAIRequestStatus.PENDING.value,
        )
    )
    return request_id


async def request_ai_review(
    session: AsyncSession,
    valkey_runtime: object,
    user: ArenaUser,
    submission_id: str,
    mode: str | None = None,
) -> AIReviewRequestOutcome:
    """Run the request workflow for ``user`` on ``submission_id``.

    The request row, the debit, the consumption transaction and the
    ``submit_to_ai`` flag are written in one transaction; the request freezes the
    mode, the key origin and the credits charged, and every later step (recovery,
    refund, history, requeue) reads them from it.

    Args:
        session: Active database session; committed here on the enqueue path.
        valkey_runtime: The process Valkey runtime the job is pushed through.
        user: The authenticated requester (must own the submission).
        submission_id: UUID of the ``arena_submissions`` row.
        mode: Submitted delivery mode (``batch`` or ``online``). Ignored for
            personal-key users; unknown values mean ``batch``.

    Returns:
        The outcome; see :class:`AIReviewRequestOutcome`.
    """
    # Owner before submission: the order arena_account_lifecycle imposes on every
    # writer. consume_ai_credit re-locks this same account further down.
    await lock_arena_user(session, user.id)
    row = (await session.execute(submission_lookup(submission_id))).one_or_none()
    if row is None or row[0] != user.id:
        return AIReviewRequestOutcome.NOT_FOUND

    review_exists = (
        await session.scalar(
            select(arena_submission_ai_reviews.c.submission_id).where(
                arena_submission_ai_reviews.c.submission_id == submission_id
            )
        )
    ) is not None
    if review_exists:
        return AIReviewRequestOutcome.COMPLETED

    if row[3]:  # submit_to_ai already set: recovery, if ever needed, is the reconciler's
        return AIReviewRequestOutcome.PENDING

    # The key origin and mode are frozen here so no later step re-derives them.
    use_platform_key = not bool(user.ai_api_key)
    if use_platform_key:
        review_mode = normalize_review_mode(mode)
        key_source = ArenaAIKeySource.PLATFORM
        cost = credits_for_mode(review_mode)
        balance = await session.scalar(
            select(arena_user_ai_credits.c.ai_backend_credits).where(arena_user_ai_credits.c.user_id == user.id)
        )
        if int(balance or 0) < cost:
            return AIReviewRequestOutcome.INSUFFICIENT_CREDIT
    else:
        review_mode = ArenaAIReviewMode.ONLINE
        key_source = ArenaAIKeySource.USER
        cost = 0

    request_id = await create_review_request(
        session,
        submission_id=submission_id,
        user_id=user.id,
        mode=review_mode,
        key_source=key_source,
        credits_charged=cost,
    )
    if cost > 0:
        consumed = await consume_ai_credit(
            user, session, submission_id=submission_id, quantity=cost, request_id=request_id
        )
        if not consumed:
            await session.rollback()
            return AIReviewRequestOutcome.INSUFFICIENT_CREDIT

    await session.execute(
        update(arena_submissions).where(arena_submissions.c.id == submission_id).values(submit_to_ai=True)
    )
    job = ArenaAIReviewJob(
        submission_id=submission_id,
        request_id=request_id,
        user_id=row[0],
        problem_id=row[1],
        language_id=row[2],
        use_platform_key=use_platform_key,
    )
    # Commit first: a crash between here and the push leaves a pending request the
    # reconciler recovers; the reverse order would lose the charge instead.
    await session.commit()
    await enqueue_arena_ai_review_job(valkey_runtime, job)
    return AIReviewRequestOutcome.ENQUEUED
