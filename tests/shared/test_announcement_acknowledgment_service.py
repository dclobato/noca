#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The acknowledgment ledger service: what is pending for whom, and the idempotent acknowledge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import announcements, arena_announcement_acknowledgments, arena_users
from shared.enumerations import AnnouncementDomain
from shared.services.announcement_acknowledgment_service import (
    acknowledge_announcement,
    pending_required_announcement,
)
from shared.services.announcement_service import AnnouncementRow, create_announcement

_ACTIVATED_AT = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture(autouse=True)
async def activated_users(session: AsyncSession) -> None:
    """Create existing active accounts with an activation distinct from creation."""
    for user_id in ("u1", "u2"):
        await session.execute(
            insert(arena_users).values(
                id=user_id,
                nome=user_id,
                email_normalizado=f"{user_id}@test.example",
                password_hash="hash",
                ativo=True,
                created_at=_ACTIVATED_AT - timedelta(days=1),
                dta_ativacao_conta=_ACTIVATED_AT,
            )
        )


async def _publish(
    session: AsyncSession,
    *,
    title: str = "Read me",
    domain: AnnouncementDomain = AnnouncementDomain.ARENA,
    required: bool = True,
    published_at: datetime | None = None,
) -> AnnouncementRow:
    """Publish a notice, optionally at a fixed time for boundary tests."""
    row = await create_announcement(
        session,
        domain=domain,
        title=title,
        body="Body.",
        required=required,
        published_by_id="admin-1",
        published_by_label="root",
    )
    if published_at is not None:
        await session.execute(
            update(announcements).where(announcements.c.id == row.id).values(published_at=published_at)
        )
    return row


async def _ledger_size(session: AsyncSession) -> int:
    """Count recorded acknowledgments."""
    return int(
        (await session.execute(select(func.count()).select_from(arena_announcement_acknowledgments))).scalar_one()
    )


@pytest.mark.asyncio
async def test_nothing_pending_without_required_arena_announcements(session: AsyncSession) -> None:
    await _publish(session, required=False)
    await _publish(session, domain=AnnouncementDomain.WEB, required=True)

    assert await pending_required_announcement(session, user_id="u1") is None


@pytest.mark.asyncio
async def test_oldest_required_announcement_is_pending_with_the_queue_size(session: AsyncSession) -> None:
    first = await _publish(session, title="First")
    await _publish(session, title="Second")
    await _publish(session, title="Third")

    pending = await pending_required_announcement(session, user_id="u1")

    assert pending is not None
    assert pending.announcement.id == first.id
    assert pending.pending_total == 3


@pytest.mark.asyncio
async def test_acknowledging_advances_the_queue_for_that_user_only(session: AsyncSession) -> None:
    first = await _publish(session, title="First")
    second = await _publish(session, title="Second")

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=first.id) is True

    next_for_u1 = await pending_required_announcement(session, user_id="u1")
    still_for_u2 = await pending_required_announcement(session, user_id="u2")
    assert next_for_u1 is not None and next_for_u1.announcement.id == second.id
    assert next_for_u1.pending_total == 1
    assert still_for_u2 is not None and still_for_u2.announcement.id == first.id
    assert still_for_u2.pending_total == 2

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=second.id) is True
    assert await pending_required_announcement(session, user_id="u1") is None


@pytest.mark.asyncio
async def test_acknowledge_is_idempotent(session: AsyncSession) -> None:
    row = await _publish(session)

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=row.id) is True
    assert await acknowledge_announcement(session, user_id="u1", announcement_id=row.id) is True

    assert await _ledger_size(session) == 1


@pytest.mark.asyncio
async def test_explicit_historical_acknowledgment_is_idempotent_and_never_creates_a_pending_notice(
    session: AsyncSession,
) -> None:
    """Preserve explicit acknowledgment of history without imposing it on the user."""
    row = await _publish(session, published_at=_ACTIVATED_AT - timedelta(hours=1))

    assert await pending_required_announcement(session, user_id="u1") is None
    assert await acknowledge_announcement(session, user_id="u1", announcement_id=row.id) is True
    assert await acknowledge_announcement(session, user_id="u1", announcement_id=row.id) is True
    assert await pending_required_announcement(session, user_id="u1") is None
    assert await _ledger_size(session) == 1


@pytest.mark.asyncio
async def test_acknowledge_refuses_what_is_not_a_required_arena_announcement(session: AsyncSession) -> None:
    optional = await _publish(session, required=False)
    web = await _publish(session, domain=AnnouncementDomain.WEB, required=True)

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=optional.id) is False
    assert await acknowledge_announcement(session, user_id="u1", announcement_id=web.id) is False
    assert await acknowledge_announcement(session, user_id="u1", announcement_id="missing") is False
    assert await _ledger_size(session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [timedelta(hours=-1), timedelta(0), timedelta(microseconds=1)])
async def test_pending_requires_publication_strictly_after_activation(session: AsyncSession, offset: timedelta) -> None:
    """Creation before activation must not make a notice between them compulsory."""
    row = await _publish(session, published_at=_ACTIVATED_AT + offset)

    pending = await pending_required_announcement(session, user_id="u1")

    if offset <= timedelta(0):
        assert pending is None
    else:
        assert pending is not None
        assert pending.announcement.id == row.id
        assert pending.pending_total == 1


@pytest.mark.asyncio
async def test_queue_order_and_count_include_only_eligible_unacknowledged_notices(session: AsyncSession) -> None:
    """Filter history, the boundary, optional/Web notices, and acknowledged notices before counting."""
    await _publish(session, published_at=_ACTIVATED_AT - timedelta(days=2))
    await _publish(session, published_at=_ACTIVATED_AT - timedelta(hours=1))
    await _publish(session, published_at=_ACTIVATED_AT)
    later = await _publish(session, published_at=_ACTIVATED_AT + timedelta(hours=2))
    first = await _publish(session, published_at=_ACTIVATED_AT + timedelta(hours=1))
    acknowledged = await _publish(session, published_at=_ACTIVATED_AT + timedelta(minutes=1))
    await _publish(session, required=False)
    await _publish(session, domain=AnnouncementDomain.WEB)
    assert await acknowledge_announcement(session, user_id="u1", announcement_id=acknowledged.id)

    pending = await pending_required_announcement(session, user_id="u1")
    assert pending is not None
    assert pending.announcement.id == first.id
    assert pending.pending_total == 2

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=first.id)
    pending = await pending_required_announcement(session, user_id="u1")
    assert pending is not None
    assert pending.announcement.id == later.id
    assert pending.pending_total == 1

    assert await acknowledge_announcement(session, user_id="u1", announcement_id=later.id)
    assert await pending_required_announcement(session, user_id="u1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("active", "activated_at"), [(True, None), (False, None), (False, _ACTIVATED_AT)])
async def test_missing_activation_or_inactive_account_has_no_compulsory_history(
    session: AsyncSession, active: bool, activated_at: datetime | None
) -> None:
    """Never infer activation from account creation for legacy or inactive accounts."""
    await session.execute(
        update(arena_users).where(arena_users.c.id == "u1").values(ativo=active, dta_ativacao_conta=activated_at)
    )
    await _publish(session)

    assert await pending_required_announcement(session, user_id="u1") is None
    assert await pending_required_announcement(session, user_id="missing") is None
    assert await _ledger_size(session) == 0
