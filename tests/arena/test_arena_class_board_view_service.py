#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""First view of a class notice, at the service level (issue #291).

Evidence for RF-04 and RT-02/RT-03: the first view is stored once and never
replaced, a read never creates a recipient, only students are recorded, and the
primitive the acknowledgment will reuse leaves the acknowledgment alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_classes import ArenaClass
from arena.models.arena_users import ArenaUser
from arena.services import arena_class_board_query_service, arena_class_board_view_service
from arena.services.arena_class_board_query_service import BoardAccess
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients, remove, stamp

FIRST = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
LATER = FIRST + timedelta(hours=3)


async def _teacher_of(session: AsyncSession, class_id: str) -> str:
    """Return the current teacher of a class."""
    arena_class = await session.get(ArenaClass, class_id)
    assert arena_class is not None
    return str(arena_class.teacher_id)


async def _read(
    session: AsyncSession, notice: Any, reader: ArenaUser, *, at: datetime = FIRST
) -> tuple[BoardAccess, bool]:
    """Resolve the reader's access and record the view exactly as a route does."""
    teacher_id = await _teacher_of(session, notice.class_id)
    access = await arena_class_board_query_service.resolve_notice_access(
        session, announcement=notice, teacher_id=teacher_id, user_id=reader.id, user_role=reader.role
    )
    recorded = await arena_class_board_view_service.record_first_view(
        session,
        announcement=notice,
        teacher_id=teacher_id,
        user_id=reader.id,
        user_role=reader.role,
        access=access,
        viewed_at=at,
    )
    return access, recorded


def _utc(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; compare them as UTC."""
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


@pytest.mark.asyncio
async def test_first_view_is_stored_once_and_never_replaced(session: AsyncSession) -> None:
    """RF-04: repetition keeps the first timestamp and a single row."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student, classmate = await make_user(session), await make_user(session)
    await enroll(session, teacher, class_id, student, classmate)
    notice = (await publish(session, teacher, class_id)).announcement

    assert await _read(session, notice, student, at=FIRST) == (BoardAccess.GENERAL, True)
    assert await _read(session, notice, student, at=LATER) == (BoardAccess.GENERAL, False)

    rows = await recipients(session, notice.id)
    assert set(rows) == {student.id, classmate.id}
    assert _utc(rows[student.id]["first_viewed_at"]) == FIRST
    # Reading is per recipient: the classmate's row is untouched.
    assert rows[classmate.id]["first_viewed_at"] is None


@pytest.mark.asyncio
async def test_a_read_never_creates_a_recipient(session: AsyncSession) -> None:
    """RF-04/RT-02: the service only updates rows that already exist."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    outsider = await make_user(session)
    notice = (await publish(session, teacher, class_id)).announcement

    stamped = await arena_class_board_view_service.mark_first_viewed(
        session, announcement_id=notice.id, user_id=outsider.id, viewed_at=FIRST
    )

    assert stamped is False and await recipients(session, notice.id) == {}


@pytest.mark.asyncio
async def test_admin_and_class_teacher_are_never_recorded_even_with_a_recipient_row(session: AsyncSession) -> None:
    """RF-04: tracking is about students; staff reads leave no trace."""
    owner = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, owner)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    future_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    # Both hold a recipient row: they were enrolled as students of the class.
    await enroll(session, owner, class_id, admin, future_teacher)
    notice = (await publish(session, owner, class_id)).announcement

    assert await _read(session, notice, admin) == (BoardAccess.GENERAL, False)
    assert await _read(session, notice, owner) == (BoardAccess.GENERAL, False)
    # A judge enrolled in somebody else's class is a student there.
    assert await _read(session, notice, future_teacher) == (BoardAccess.GENERAL, True)

    rows = await recipients(session, notice.id)
    assert rows[admin.id]["first_viewed_at"] is None and owner.id not in rows
    assert not arena_class_board_view_service.can_record_view(
        teacher_id=future_teacher.id,
        user_id=future_teacher.id,
        user_role=future_teacher.role,
        access=BoardAccess.GENERAL,
    )


@pytest.mark.asyncio
async def test_removed_student_is_recorded_only_through_a_pending_compulsory_notice(session: AsyncSession) -> None:
    """RF-04/RT-04: the exceptional reader is recorded; without access nothing is."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    common = (await publish(session, teacher, class_id, title="Common")).announcement
    pending = (await publish(session, teacher, class_id, title="Pending", required=True)).announcement
    settled = (await publish(session, teacher, class_id, title="Settled", required=True)).announcement
    await stamp(session, settled.id, student.id, acknowledged_at=FIRST)
    await remove(session, teacher, class_id, student)

    assert await _read(session, common, student) == (BoardAccess.NONE, False)
    assert await _read(session, settled, student) == (BoardAccess.NONE, False)
    assert await _read(session, pending, student) == (BoardAccess.EXCEPTIONAL, True)

    assert (await recipients(session, common.id))[student.id]["first_viewed_at"] is None
    assert (await recipients(session, settled.id))[student.id]["first_viewed_at"] is None
    assert _utc((await recipients(session, pending.id))[student.id]["first_viewed_at"]) == FIRST


@pytest.mark.asyncio
async def test_marking_the_view_and_the_acknowledgment_do_not_disturb_each_other(session: AsyncSession) -> None:
    """RF-04: the guarantee the acknowledgment reuses -- acknowledging implies viewing.

    An acknowledgment arriving first is given its own instant as the first view;
    a view that already exists is kept. Neither write touches the other column.
    """
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    unseen, seen = await make_user(session), await make_user(session)
    await enroll(session, teacher, class_id, unseen, seen)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    mark = arena_class_board_view_service.mark_first_viewed

    assert await mark(session, announcement_id=notice.id, user_id=seen.id, viewed_at=FIRST)
    # What the acknowledgment service will do: stamp its column, then ensure the view.
    for user in (unseen, seen):
        await stamp(session, notice.id, user.id, acknowledged_at=LATER)
    assert await mark(session, announcement_id=notice.id, user_id=unseen.id, viewed_at=LATER) is True
    assert await mark(session, announcement_id=notice.id, user_id=seen.id, viewed_at=LATER) is False

    rows = await recipients(session, notice.id)
    assert (_utc(rows[unseen.id]["first_viewed_at"]), _utc(rows[unseen.id]["acknowledged_at"])) == (LATER, LATER)
    assert (_utc(rows[seen.id]["first_viewed_at"]), _utc(rows[seen.id]["acknowledged_at"])) == (FIRST, LATER)
