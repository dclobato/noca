#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for arena.services.admin_ai_requeue_service.

The insert helpers are imported from the AI usage dashboard tests rather than
duplicated, following the convention other admin test modules use.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_ai_credit_transactions  # noqa: F401 — register ORM mapper
import arena.models.arena_submissions  # noqa: F401 — register ORM mapper
import arena.models.arena_users  # noqa: F401 — register ORM mapper
from arena.models.arena_users import ArenaUser
from arena.services import admin_ai_requeue_service
from arena.services.admin_ai_requeue_service import (
    AdminAIRequeueOutcome,
    requeue_failed_ai_review,
)
from shared.db_schema.arena.arena_ai_credit_transactions import arena_ai_credit_transactions
from shared.db_schema.arena.arena_ai_review_requests import arena_ai_review_requests
from shared.db_schema.arena.arena_submissions import arena_submissions
from tests.arena.test_admin_dashboard_ai_usage import (
    _insert_ai_review,
    _insert_batch_job,
    _insert_submission,
    _make_user,
)

_ADMIN_ID = "admin-1"


async def _credit_rows(session: AsyncSession, user_id: str) -> list[sa.Row[tuple[str, int]]]:
    """Return every credit transaction for a user, oldest first."""
    result = await session.execute(
        sa.select(
            arena_ai_credit_transactions.c.transaction_type,
            arena_ai_credit_transactions.c.amount,
            arena_ai_credit_transactions.c.admin_id,
            arena_ai_credit_transactions.c.submission_id,
        )
        .where(arena_ai_credit_transactions.c.user_id == user_id)
        .order_by(arena_ai_credit_transactions.c.created_at, arena_ai_credit_transactions.c.id)
    )
    return list(result.all())


async def _clear_flag(session: AsyncSession, submission_id: str) -> None:
    """Stand in for the aiassistant failure path clearing submit_to_ai."""
    await session.execute(
        sa.update(arena_submissions).where(arena_submissions.c.id == submission_id).values(submit_to_ai=False)
    )


async def _submit_to_ai(session: AsyncSession, submission_id: str) -> bool:
    """Read back the submission's submit_to_ai flag."""
    value = await session.scalar(
        sa.select(arena_submissions.c.submit_to_ai).where(arena_submissions.c.id == submission_id)
    )
    return bool(value)


async def _batch_row_exists(session: AsyncSession, submission_id: str) -> bool:
    """Whether the submission still has an arena_ai_batch_jobs row."""
    from shared.db_schema.arena import arena_ai_batch_jobs

    found = await session.scalar(
        sa.select(arena_ai_batch_jobs.c.id).where(arena_ai_batch_jobs.c.submission_id == submission_id)
    )
    return found is not None


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_requeue_rejects_missing_submission(session: AsyncSession) -> None:
    """An unknown submission id yields NOT_FOUND and writes nothing."""
    result = await requeue_failed_ai_review(session, submission_id=str(uuid.uuid4()), admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.NOT_FOUND
    assert result.job is None


@pytest.mark.asyncio
async def test_requeue_rejects_submission_with_review(session: AsyncSession) -> None:
    """A stored review means there is nothing to retry."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await _insert_ai_review(session, sub_id)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.COMPLETED
    assert result.job is None
    assert await _credit_rows(session, user.id) == []


@pytest.mark.asyncio
async def test_requeue_rejects_already_flagged_submission(session: AsyncSession) -> None:
    """submit_to_ai already set means a request is in flight; this is the double-submit guard."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await session.execute(
        sa.update(arena_submissions).where(arena_submissions.c.id == sub_id).values(submit_to_ai=True)
    )

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.PENDING
    assert result.job is None
    assert await _credit_rows(session, user.id) == []


@pytest.mark.asyncio
async def test_requeue_rejects_submission_without_batch_row(session: AsyncSession) -> None:
    """A personal-key failure leaves no batch row and is not requeueable here."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.NOT_FAILED
    assert await _credit_rows(session, user.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("local_status", ["completed", "cancelled", "staged", "submitted", "polling"])
async def test_requeue_rejects_non_failed_batch_statuses(session: AsyncSession, local_status: str) -> None:
    """Only failed and expired are requeueable; cancelled and completed deliberately are not."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status=local_status)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.NOT_FAILED
    assert result.job is None
    assert await _credit_rows(session, user.id) == []


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("local_status", ["failed", "expired"])
async def test_requeue_grants_and_consumes_a_credit(session: AsyncSession, local_status: str) -> None:
    """The owner is granted one credit and it is immediately consumed, netting zero."""
    user = await _make_user(session, credits=5)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status=local_status)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.REQUEUED
    assert result.job is not None
    assert result.owner_id == user.id
    assert result.previous_batch_status == local_status

    assert user.ai_backend_credits == 5  # net zero
    rows = await _credit_rows(session, user.id)
    assert [(r[0], r[1]) for r in rows] == [("topup", 1), ("consumption", -1)]
    assert rows[0][2] == _ADMIN_ID  # topup attributed to the admin
    assert rows[1][3] == sub_id  # consumption tied to the submission

    assert await _submit_to_ai(session, sub_id) is True


@pytest.mark.asyncio
async def test_requeue_job_carries_submission_identity(session: AsyncSession) -> None:
    """The published job describes the submission, not the acting admin."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.job is not None
    assert result.job.submission_id == sub_id
    assert result.job.user_id == user.id


@pytest.mark.asyncio
async def test_requeue_succeeds_when_owner_has_no_credits(session: AsyncSession) -> None:
    """The grant funds the consumption, so a zero balance does not block the admin."""
    user = await _make_user(session, credits=0)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.REQUEUED
    assert user.ai_backend_credits == 0


class _StubSecretsManager:
    """Round-trips EncryptedString without real cryptography, for this module only."""

    def encrypt(self, plaintext: bytes) -> tuple[str, bytes]:
        """Return a version tag and the plaintext unchanged."""
        return "v1", plaintext

    def decrypt(self, ciphertext: bytes, version_hint: str) -> tuple[str, bytes]:
        """Return the version hint and the stored bytes unchanged."""
        return version_hint, ciphertext


@pytest.fixture
def encrypted_columns() -> Iterator[None]:
    """Register a stub SecretsManager so EncryptedString columns can be written."""
    import shared.db_schema.custom_types as custom_types

    previous = custom_types._secrets_manager
    custom_types.init_encrypted_string(_StubSecretsManager())  # type: ignore[arg-type]
    try:
        yield
    finally:
        custom_types._secrets_manager = previous


@pytest.mark.asyncio
async def test_requeue_freezes_platform_key_even_with_a_personal_key(
    session: AsyncSession, encrypted_columns: None
) -> None:
    """An admin-funded retry must never spend the owner's personal OpenAI key."""
    user = await _make_user(session)
    user.ai_api_key = "sk-personal-key"
    await session.flush()
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.REQUEUED
    assert result.job is not None
    assert result.job.use_platform_key is True
    rows = await _credit_rows(session, user.id)
    assert [(r[0], r[1]) for r in rows] == [("topup", 1), ("consumption", -1)]


@pytest.mark.asyncio
async def test_requeue_leaves_the_terminal_batch_row_in_place(session: AsyncSession) -> None:
    """Deleting it is the aiassistant worker's job; doing it here would blind its guard."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")

    await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert await _batch_row_exists(session, sub_id) is True


# ---------------------------------------------------------------------------
# Locking, compensation, and the full credit lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_requeue_locks_through_the_shared_account_helper(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner must be locked before the submission, which is what the helper does.

    ``shared.services.arena_account_lifecycle`` fixes that order for every
    writer; taking the submission first would deadlock against account deletion
    and the aiassistant result writers. SQLite cannot demonstrate this, so the
    test pins the call instead: the workflow is gated on the shared helper.
    """
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    calls: list[str] = []

    async def _refuse(database: object, submission_id: str) -> bool:
        calls.append(submission_id)
        return False

    monkeypatch.setattr(admin_ai_requeue_service, "lock_arena_submission", _refuse)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert calls == [sub_id]
    assert result.outcome is AdminAIRequeueOutcome.NOT_FOUND
    assert await _credit_rows(session, user.id) == []


@pytest.mark.asyncio
async def test_failed_retry_leaves_the_owner_one_credit_ahead(session: AsyncSession) -> None:
    """Accepted compensation policy: the aiassistant failure path refunds the granted credit.

    Grant +1, consume -1, then a second failure refunds +1, so the owner ends up
    one credit better off than before the admin acted.
    """
    from aiassistant.db.credit_queries import refund_ai_credit_for_submission

    user = await _make_user(session, credits=5)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)
    assert user.ai_backend_credits == 5

    # The retry fails again: aiassistant clears the flag and refunds.
    conn = await session.connection()
    await refund_ai_credit_for_submission(conn, user.id, sub_id)
    await _clear_flag(session, sub_id)
    await session.refresh(user)

    assert user.ai_backend_credits == 6
    assert [r[0] for r in await _credit_rows(session, user.id)] == ["topup", "consumption", "refund"]


@pytest.mark.asyncio
async def test_a_twice_failed_submission_can_be_requeued_again(session: AsyncSession) -> None:
    """Requeue is repeatable: the row returns to a requeueable state after each failure."""
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)
    # The retry fails in turn: its request ends, which is what makes it requeueable again.
    await session.execute(
        sa.update(arena_ai_review_requests)
        .where(arena_ai_review_requests.c.submission_id == sub_id)
        .values(status="failed")
    )
    await _clear_flag(session, sub_id)

    second = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert second.outcome is AdminAIRequeueOutcome.REQUEUED


@pytest.mark.asyncio
async def test_requeue_rejects_a_submission_whose_owner_is_gone(session: AsyncSession) -> None:
    """The shared lock helper refuses first, so this reads NOT_FOUND rather than OWNER_MISSING.

    Defensive either way: arena_submissions.user_id is ON DELETE RESTRICT, so
    PostgreSQL cannot reach this state.
    """
    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await session.execute(sa.delete(ArenaUser.__table__).where(ArenaUser.__table__.c.id == user.id))
    session.expunge(user)

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.NOT_FOUND


@pytest.mark.asyncio
async def test_failed_immediate_request_is_requeued_as_a_batch_request(session: AsyncSession) -> None:
    """RF-07: a failed immediate request has no batch row, yet is requeueable, always in batch mode."""
    from sqlalchemy import insert, select

    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _clear_flag(session, sub_id)
    await session.execute(
        insert(arena_ai_review_requests).values(
            id="req-online-failed",
            submission_id=sub_id,
            user_id=user.id,
            mode="online",
            key_source="platform",
            credits_charged=2,
            status="failed",
        )
    )
    await session.flush()

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.REQUEUED
    assert result.job is not None and result.job.request_id is not None
    new = (
        (
            await session.execute(
                select(arena_ai_review_requests).where(arena_ai_review_requests.c.id == result.job.request_id)
            )
        )
        .mappings()
        .one()
    )
    assert (new["mode"], new["key_source"], new["origin"], new["credits_charged"], new["status"]) == (
        "batch",
        "platform",
        "admin_requeue",
        1,
        "pending",
    )
    rows = (
        (
            await session.execute(
                select(arena_ai_credit_transactions).where(arena_ai_credit_transactions.c.request_id == new["id"])
            )
        )
        .mappings()
        .all()
    )
    assert sorted(r["transaction_type"] for r in rows) == ["consumption", "topup"]


@pytest.mark.asyncio
async def test_submission_with_a_pending_request_is_not_requeueable(session: AsyncSession) -> None:
    from sqlalchemy import insert

    user = await _make_user(session)
    sub_id = await _insert_submission(session, user.id)
    await _clear_flag(session, sub_id)
    await session.execute(
        insert(arena_ai_review_requests).values(
            id="req-pending",
            submission_id=sub_id,
            user_id=user.id,
            mode="batch",
            key_source="platform",
            credits_charged=1,
            status="pending",
        )
    )
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status="failed")
    await session.flush()

    result = await requeue_failed_ai_review(session, submission_id=sub_id, admin_id=_ADMIN_ID)

    assert result.outcome is AdminAIRequeueOutcome.NOT_FAILED
