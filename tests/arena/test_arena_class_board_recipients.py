#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recipient lifecycle of class notices across enrolment, removal and re-entry (issue #290).

Evidence for RF-03 and RT-02/RT-03: recipients are materialized at publication
and at every enrolment, survive removal with their timestamps, and are never
derived from the dated membership history. Account-deletion effects (RT-02) are
covered here on the schema level; the concurrent cases live in the PostgreSQL
module.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_membership_service
from shared.db_schema.arena import (
    arena_class_announcement_recipients,
    arena_class_announcements,
    arena_class_memberships,
    arena_users,
)
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, publish, recipients, remove, stamp


async def _pairs(session: AsyncSession, user_id: str) -> set[str]:
    """Return the ids of the notices addressed to a user."""
    table = arena_class_announcement_recipients
    return set(await session.scalars(select(table.c.announcement_id).where(table.c.user_id == user_id)))


@pytest.mark.asyncio
async def test_direct_enrolment_receives_the_whole_earlier_history(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    other_class = await make_class(session, teacher)
    common = (await publish(session, teacher, class_id)).announcement
    required = (await publish(session, teacher, class_id, required=True)).announcement
    elsewhere = (await publish(session, teacher, other_class)).announcement
    newcomer = await make_user(session)

    await enroll(session, teacher, class_id, newcomer)

    assert await _pairs(session, newcomer.id) == {common.id, required.id}
    assert elsewhere.id not in await _pairs(session, newcomer.id)
    rows = await recipients(session, required.id)
    assert rows[newcomer.id]["required"] is True and rows[newcomer.id]["acknowledged_at"] is None
    assert (await recipients(session, common.id))[newcomer.id]["required"] is False


@pytest.mark.asyncio
async def test_approved_request_receives_the_history_and_denied_one_does_not(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher, allow_self_registration=True)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    approved, denied = await make_user(session), await make_user(session)
    requests = {
        user.id: await arena_class_membership_service.request_registration(session, user_id=user.id, class_id=class_id)
        for user in (approved, denied)
    }
    # A pending request is not a membership.
    assert await _pairs(session, approved.id) == set()

    for user, approve in ((approved, True), (denied, False)):
        await arena_class_membership_service.decide_registration(
            session,
            actor_id=teacher.id,
            actor_role=teacher.role,
            request_id=requests[user.id].id,
            approve=approve,
            on_date=TODAY,
        )

    assert await _pairs(session, approved.id) == {notice.id}
    assert await _pairs(session, denied.id) == set()


@pytest.mark.asyncio
async def test_removal_keeps_rows_and_timestamps_and_blocks_new_recipients(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    before = (await publish(session, teacher, class_id, required=True)).announcement
    viewed_at = datetime(2026, 3, 1, 12, tzinfo=UTC)
    await stamp(session, before.id, student.id, first_viewed_at=viewed_at)

    await remove(session, teacher, class_id, student)
    after = await publish(session, teacher, class_id, required=True)

    assert after.recipient_ids == ()
    assert await _pairs(session, student.id) == {before.id}
    row = (await recipients(session, before.id))[student.id]
    assert row["first_viewed_at"].replace(tzinfo=UTC) == viewed_at and row["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_reentry_creates_only_missing_pairs_and_resets_nothing(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student, on=TODAY - timedelta(days=3))
    first = (await publish(session, teacher, class_id, required=True)).announcement
    stamped = datetime(2026, 3, 1, 12, tzinfo=UTC)
    await stamp(session, first.id, student.id, first_viewed_at=stamped, acknowledged_at=stamped)
    added_at = (await recipients(session, first.id))[student.id]["added_at"]
    await remove(session, teacher, class_id, student, on=TODAY - timedelta(days=2))
    missed = (await publish(session, teacher, class_id, required=True)).announcement

    await enroll(session, teacher, class_id, student, on=TODAY)

    assert await _pairs(session, student.id) == {first.id, missed.id}
    kept = (await recipients(session, first.id))[student.id]
    assert kept["added_at"] == added_at
    assert kept["acknowledged_at"].replace(tzinfo=UTC) == stamped
    assert kept["first_viewed_at"].replace(tzinfo=UTC) == stamped
    assert (await recipients(session, missed.id))[student.id]["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_same_day_flips_do_not_lose_or_duplicate_recipients(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    while_member = (await publish(session, teacher, class_id, required=True)).announcement
    await remove(session, teacher, class_id, student)
    while_removed = (await publish(session, teacher, class_id, required=True)).announcement
    # The dated history now holds one REMOVED row for today: it cannot tell
    # that the student was a member when the first notice was published.
    history = (
        await session.execute(
            select(arena_class_memberships.c.status).where(arena_class_memberships.c.user_id == student.id)
        )
    ).all()
    assert len(history) == 1
    assert await _pairs(session, student.id) == {while_member.id}

    await enroll(session, teacher, class_id, student)
    await enroll(session, teacher, class_id, student)  # repeating an enrolment adds nothing

    assert await _pairs(session, student.id) == {while_member.id, while_removed.id}
    assert len(await recipients(session, while_member.id)) == 1


@pytest.mark.asyncio
async def test_finished_class_keeps_materializing(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=60), finishes_on=TODAY - timedelta(days=30)
    )
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    late = await make_user(session)

    await enroll(session, teacher, class_id, late)

    assert await _pairs(session, late.id) == {notice.id}


@pytest.mark.asyncio
async def test_account_deletion_cascades_recipient_rows_and_keeps_the_authors_notice(session: AsyncSession) -> None:
    await session.execute(select(1))
    connection = await session.connection()
    if connection.dialect.name == "sqlite":
        await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    admin = await make_user(session, ArenaRole.ARENA_ADMIN, name="Admin Author")
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student, classmate = await make_user(session), await make_user(session)
    await enroll(session, teacher, class_id, student, classmate)
    notice = (await publish(session, admin, class_id)).announcement

    # Deleting the recipient and the author, as account deletion's final statement does.
    await session.execute(delete(arena_users).where(arena_users.c.id.in_([student.id, admin.id])))

    assert set(await recipients(session, notice.id)) == {classmate.id}
    stored = (
        (await session.execute(select(arena_class_announcements).where(arena_class_announcements.c.id == notice.id)))
        .mappings()
        .one()
    )
    assert (stored["published_by_id"], stored["published_by_label"]) == (admin.id, "Admin Author")
