#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Behavior tests for notifications tied to actual badge grants."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_notifications, arena_user_badges
from shared.enumerations import ARENA_BADGE_METADATA, ArenaBadge, ArenaNotificationKind, Verdict
from shared.services import arena_badge_writer
from shared.services.arena_badge_writer import apply_badge_awards
from shared.services.arena_badges import compute_badge_awards
from shared.services.arena_notification_service import (
    ArenaNotificationDraft,
    create_arena_notification,
    create_arena_notifications,
    list_latest_arena_notifications,
)
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

pytestmark = pytest.mark.asyncio
_WHEN = datetime(2026, 6, 22, 12, tzinfo=UTC)


async def _seed(session: AsyncSession) -> tuple[str, str]:
    """Create a user with one accepted submission for notification tests."""
    user = await _new_user(session)
    problem = await _new_problem(session, user)
    return user, await _submit(session, user, problem, Verdict.AC, _WHEN)


@pytest.mark.parametrize("full_reconcile", [False, True])
@pytest.mark.parametrize("badge_count", [1, 2])
async def test_new_grants_notify_once_and_existing_badges_stay_silent(
    session: AsyncSession, full_reconcile: bool, badge_count: int
) -> None:
    """Both cycle modes notify actual new grants, including historical awards."""
    user, submission = await _seed(session)
    badges = [ArenaBadge.HELLO_WORLD, ArenaBadge.ONE_SHOT][:badge_count]
    desired = {(user, badge): submission for badge in badges}
    first = await apply_badge_awards(session, desired, full_reconcile=full_reconcile)
    assert first.inserted == badge_count
    awards = (await session.execute(select(arena_user_badges))).all()
    notifications = (await session.execute(select(arena_notifications))).mappings().all()
    assert len(notifications) == 1
    notification = notifications[0]
    assert notification["source_ref"] == min(award.id for award in awards)
    assert notification["user_id"] == user
    assert notification["notification_kind"] == ArenaNotificationKind.BADGE_AWARDED.value
    assert notification["title"] == ("Badge earned" if badge_count == 1 else "Badges earned")
    for badge in badges:
        assert ARENA_BADGE_METADATA[badge.value]["label"] in notification["message"]
    if badge_count == 1:
        assert "Requirement: Solve at least one problem." in notification["message"]
    else:
        assert "You earned 2 badges:" in notification["message"]
    assert notification["message"].endswith(".")
    assert notification["target_url"] is None
    assert notification["context"] == {"badges": sorted(badge.value for badge in badges)}
    assert notification["read_at"] is None

    second = await apply_badge_awards(session, desired, full_reconcile=full_reconcile)
    assert second.inserted == 0
    assert len((await session.execute(select(arena_notifications))).all()) == 1

    # Removing a notification does not make an existing badge a new grant.
    await session.execute(delete(arena_notifications))
    await apply_badge_awards(session, desired, full_reconcile=full_reconcile)
    assert (await session.execute(select(arena_notifications))).all() == []


async def test_reanchoring_and_revocation_are_silent_but_reearning_notifies(session: AsyncSession) -> None:
    """A surviving award is silent; a new grant after revocation has a fresh id."""
    user, submission = await _seed(session)
    desired = {(user, ArenaBadge.HELLO_WORLD): submission}
    await apply_badge_awards(session, desired, full_reconcile=False)
    first_id = (await session.execute(select(arena_user_badges.c.id))).scalar_one()
    problem = await _new_problem(session, user)
    later = await _submit(session, user, problem, Verdict.AC, _WHEN)
    desired = {(user, ArenaBadge.HELLO_WORLD): later}
    counts = await apply_badge_awards(session, desired, full_reconcile=True)
    assert counts.reanchored == 1
    assert len((await session.execute(select(arena_notifications))).all()) == 1
    counts = await apply_badge_awards(session, {}, full_reconcile=True)
    assert counts.revoked == 1
    assert len((await session.execute(select(arena_notifications))).all()) == 1
    counts = await apply_badge_awards(session, desired, full_reconcile=True)
    assert counts.inserted == 1
    new_id = (await session.execute(select(arena_user_badges.c.id))).scalar_one()
    assert new_id != first_id
    refs = set((await session.execute(select(arena_notifications.c.source_ref))).scalars())
    assert refs == {first_id, new_id}


async def test_conflicting_insert_does_not_notify_or_count_a_grant(session: AsyncSession) -> None:
    """A stale ledger snapshot cannot turn ON CONFLICT into a phantom award."""
    user, submission = await _seed(session)
    desired = {(user, ArenaBadge.HELLO_WORLD): submission}
    await apply_badge_awards(session, desired, full_reconcile=False)
    await session.execute(delete(arena_notifications))
    assert await arena_badge_writer._insert_missing(session, desired, {}) == (0, 0)  # rows, users notified
    assert (await session.execute(select(arena_notifications))).all() == []
    desired[(user, ArenaBadge.ONE_SHOT)] = submission
    assert await arena_badge_writer._insert_missing(session, desired, {}) == (1, 1)
    notification = (await session.execute(select(arena_notifications))).mappings().one()
    assert notification["context"] == {"badges": ["oneshot"]}
    assert notification["title"] == "Badge earned"


async def test_caller_rollback_removes_grant_and_notification(session: AsyncSession) -> None:
    """The writer never commits either half of the award transaction."""
    user, submission = await _seed(session)
    async with session.begin_nested() as transaction:
        await apply_badge_awards(session, {(user, ArenaBadge.HELLO_WORLD): submission}, full_reconcile=False)
        assert len((await session.execute(select(arena_notifications))).all()) == 1
        await transaction.rollback()
    assert (await session.execute(select(arena_user_badges))).all() == []
    assert (await session.execute(select(arena_notifications))).all() == []


async def test_notification_failure_rolls_back_badge_grant(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted notification leaves no silently committed badge."""
    user, submission = await _seed(session)
    monkeypatch.setattr(
        arena_badge_writer, "create_arena_notifications", AsyncMock(side_effect=RuntimeError("notification failure"))
    )
    with pytest.raises(RuntimeError, match="notification failure"):
        async with session.begin_nested():
            await apply_badge_awards(session, {(user, ArenaBadge.HELLO_WORLD): submission}, full_reconcile=False)
    assert (await session.execute(select(arena_user_badges))).all() == []
    assert (await session.execute(select(arena_notifications))).all() == []


async def test_full_badge_service_emits_notifications_only_on_first_cycle(session: AsyncSession) -> None:
    """The rating entrypoint includes historical grants and remains idempotent."""
    user, _ = await _seed(session)
    await compute_badge_awards(session, full_reconcile=True)
    awards = (await session.execute(select(arena_user_badges).where(arena_user_badges.c.user_id == user))).all()
    assert awards
    notifications = (await session.execute(select(arena_notifications))).mappings().all()
    assert len(notifications) == 1
    assert notifications[0]["context"]["badges"] == sorted(award.badge.value for award in awards)
    assert await compute_badge_awards(session, full_reconcile=True) == 0
    assert len((await session.execute(select(arena_notifications))).all()) == 1


async def test_historical_badges_are_grouped_per_user_and_inserted_together(session: AsyncSession) -> None:
    """Twenty retroactive badges occupy one topbar slot, with one bulk insert."""
    user, submission = await _seed(session)
    other, other_submission = await _seed(session)
    judgment_notice = await create_arena_notification(
        session,
        user_id=user,
        notification_kind=ArenaNotificationKind.SUBMISSION_JUDGED,
        title="Submission judged",
        message="View your result.",
    )
    badges = list(ArenaBadge)[:20]
    desired = {(user, badge): submission for badge in badges}
    desired[(other, ArenaBadge.HELLO_WORLD)] = other_submission
    inserts: list[str] = []

    def record_insert(
        _conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: bool
    ) -> None:
        """Record actual notification INSERTs while the grants are written."""
        if statement.startswith("INSERT INTO arena_notifications"):
            inserts.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record_insert)
    try:
        counts = await apply_badge_awards(session, desired, full_reconcile=True)
    finally:
        event.remove(engine, "before_cursor_execute", record_insert)
    assert counts.inserted == 21
    assert len(inserts) == 1
    latest = await list_latest_arena_notifications(session, user_id=user)
    assert len(latest) == 2
    assert judgment_notice in {row["id"] for row in latest}
    summary = next(row for row in latest if row["notification_kind"] == ArenaNotificationKind.BADGE_AWARDED.value)
    assert "You earned 20 badges:" in summary["message"]
    assert summary["context"] == {"badges": sorted(badge.value for badge in badges)}
    other_notices = await list_latest_arena_notifications(session, user_id=other)
    assert len(other_notices) == 1
    assert other_notices[0]["context"] == {"badges": [ArenaBadge.HELLO_WORLD.value]}


async def test_notification_batches_are_bounded_idempotent_and_empty_safe(session: AsyncSession) -> None:
    """Bulk notifications handle deploy-sized lists and duplicate event refs."""
    user = await _new_user(session)
    drafts = [
        ArenaNotificationDraft(
            user_id=user,
            notification_kind=ArenaNotificationKind.BADGE_AWARDED,
            title="Badge earned",
            message="You earned a badge.",
            source_ref=f"award-{index}",
        )
        for index in range(1001)
    ]
    assert await create_arena_notifications(session, []) == []
    assert len(await create_arena_notifications(session, drafts)) == 1001
    await create_arena_notifications(session, drafts)
    assert len((await session.execute(select(arena_notifications))).all()) == 1001
