#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Pending compulsory class notices and their acknowledgment (issue #292).

Covers RF-06 (what a user owes), RF-04 (acknowledging implies viewing, first
timestamps kept) and the RF-03 pendings that survive removal, re-entry and the
end of the class. Real concurrency is in the PostgreSQL module.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.services.arena_class_board_acknowledgment_service import (
    acknowledge_class_notice,
    oldest_pending_class_notice,
)
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, publish, recipients, remove, stamp

T0 = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _same(left: datetime | None, right: datetime) -> bool:
    """Compare a stored timestamp with an aware one; SQLite returns it naive."""
    return left is not None and left.replace(tzinfo=UTC) == right


async def _setup(session: AsyncSession) -> tuple[ArenaUser, str, ArenaUser]:
    """Create a teacher, their class and one enrolled student."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    return teacher, class_id, student


@pytest.mark.asyncio
async def test_only_the_users_own_unacknowledged_compulsory_rows_are_pending(session: AsyncSession) -> None:
    """RF-06/RT-05: oldest first, count of the caller's rows only, common notices never queued."""
    teacher, class_id, student = await _setup(session)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    other_class = await make_class(session, other_teacher)
    stranger = await make_user(session)
    await enroll(session, other_teacher, other_class, stranger)

    await publish(session, teacher, class_id, title="Common")
    first = (await publish(session, teacher, class_id, title="First", required=True)).announcement
    await publish(session, teacher, class_id, title="Second", required=True)
    await publish(session, other_teacher, other_class, title="Elsewhere", required=True)

    pending = await oldest_pending_class_notice(session, user_id=student.id)
    elsewhere = await oldest_pending_class_notice(session, user_id=stranger.id)

    assert pending is not None and elsewhere is not None
    assert (pending.announcement.id, pending.pending_total) == (first.id, 2)
    assert pending.class_name.startswith("Class ")
    assert (elsewhere.announcement.title, elsewhere.pending_total) == ("Elsewhere", 1)
    assert await oldest_pending_class_notice(session, user_id=teacher.id) is None


@pytest.mark.asyncio
async def test_acknowledging_an_unviewed_notice_stamps_both_timestamps_at_one_instant(session: AsyncSession) -> None:
    """RF-04: acknowledging implies viewing, at the same instant."""
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id, required=True)).announcement

    assert await acknowledge_class_notice(
        session, class_id=class_id, announcement_id=notice.id, user_id=student.id, acknowledged_at=T0
    )

    row = (await recipients(session, notice.id))[student.id]
    assert _same(row["acknowledged_at"], T0) and _same(row["first_viewed_at"], T0)
    assert await oldest_pending_class_notice(session, user_id=student.id) is None


@pytest.mark.asyncio
async def test_acknowledging_keeps_an_earlier_first_view_and_repeating_keeps_everything(
    session: AsyncSession,
) -> None:
    """RF-04/RF-06: idempotent; no first timestamp is ever replaced."""
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await stamp(session, notice.id, student.id, first_viewed_at=T0)
    target = {"class_id": class_id, "announcement_id": notice.id, "user_id": student.id}

    assert await acknowledge_class_notice(session, **target, acknowledged_at=T0 + timedelta(hours=1))
    assert await acknowledge_class_notice(session, **target, acknowledged_at=T0 + timedelta(hours=5))

    row = (await recipients(session, notice.id))[student.id]
    assert _same(row["first_viewed_at"], T0)
    assert _same(row["acknowledged_at"], T0 + timedelta(hours=1))


@pytest.mark.asyncio
async def test_acknowledgment_is_refused_without_an_own_compulsory_row_of_that_class(session: AsyncSession) -> None:
    """RF-06: another user, a common notice and a class mismatch change nothing."""
    teacher, class_id, student = await _setup(session)
    classmate = await make_user(session)
    await enroll(session, teacher, class_id, classmate)
    outsider = await make_user(session)
    other_class = await make_class(session, teacher)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    common = (await publish(session, teacher, class_id, title="Common")).announcement

    assert not await acknowledge_class_notice(
        session, class_id=class_id, announcement_id=notice.id, user_id=outsider.id
    )
    assert not await acknowledge_class_notice(session, class_id=class_id, announcement_id=common.id, user_id=student.id)
    assert not await acknowledge_class_notice(
        session, class_id=other_class, announcement_id=notice.id, user_id=student.id
    )
    assert not await acknowledge_class_notice(session, class_id=class_id, announcement_id="missing", user_id=student.id)
    assert await acknowledge_class_notice(session, class_id=class_id, announcement_id=notice.id, user_id=student.id)

    rows = await recipients(session, notice.id)
    assert rows[student.id]["acknowledged_at"] is not None
    assert rows[classmate.id]["acknowledged_at"] is None and rows[classmate.id]["first_viewed_at"] is None
    assert outsider.id not in rows
    assert (await recipients(session, common.id))[student.id]["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_pendings_survive_removal_and_the_end_of_the_class(session: AsyncSession) -> None:
    """RF-03/RF-06: a removed student and a finished class still owe, also when already viewed."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=60), finishes_on=TODAY - timedelta(days=1)
    )
    student = await make_user(session)
    await enroll(session, teacher, class_id, student, on=TODAY - timedelta(days=30))
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await stamp(session, notice.id, student.id, first_viewed_at=T0)
    await remove(session, teacher, class_id, student)
    await publish(session, teacher, class_id, title="After removal", required=True)

    pending = await oldest_pending_class_notice(session, user_id=student.id)

    assert pending is not None
    assert (pending.announcement.id, pending.pending_total) == (notice.id, 1)
    assert await acknowledge_class_notice(session, class_id=class_id, announcement_id=notice.id, user_id=student.id)
    assert await oldest_pending_class_notice(session, user_id=student.id) is None


@pytest.mark.asyncio
async def test_late_enrolment_owes_earlier_notices_and_re_entry_owes_only_the_unacknowledged(
    session: AsyncSession,
) -> None:
    """RF-03: class retroactivity on enrolment; re-entry does not reopen an acknowledgment."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    earlier = (await publish(session, teacher, class_id, title="Earlier", required=True)).announcement
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    pending = await oldest_pending_class_notice(session, user_id=student.id)
    assert pending is not None and pending.announcement.id == earlier.id

    assert await acknowledge_class_notice(session, class_id=class_id, announcement_id=earlier.id, user_id=student.id)
    await remove(session, teacher, class_id, student)
    missed = (await publish(session, teacher, class_id, title="Missed", required=True)).announcement
    await enroll(session, teacher, class_id, student)

    pending = await oldest_pending_class_notice(session, user_id=student.id)
    assert pending is not None
    assert (pending.announcement.id, pending.pending_total) == (missed.id, 1)
