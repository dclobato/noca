#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proofs for the class notice board (issues #290 and #291, RT-03).

SQLite has a single writer and ignores advisory and row locks, so the ordering
of publication against enrolment and removal, the all-or-nothing publication
and the interaction with account deletion and teacher transfer are shown here
with genuinely independent connections. So is the first view of a notice (#291):
racing reads keep the first timestamp, a view and an acknowledgment racing on
the same row both survive, and a deleted account leaves the tracking. Follows the
"try, then skip" contract
of the other ``*_postgresql.py`` modules.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models  # noqa: F401
from arena.models.arena_users import ArenaUser
from arena.services import (
    arena_class_board_recipient_service,
    arena_class_board_tracking_service,
    arena_class_board_view_service,
    arena_class_membership_service,
    arena_class_service,
)
from arena.services.admin_user_deletion_service import delete_account
from arena.services.arena_class_service import ArenaClassPermissionError, ArenaClassValidationError
from shared.db_schema.arena import (
    arena_class_announcements,
    arena_classes,
    arena_users,
)
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_user
from tests.arena.class_board_helpers import TODAY, enroll, publish, recipients, remove, stamp
from tests.arena.class_board_postgres_fixtures import (  # noqa: F401 -- registers the fixtures
    WAIT,
    postgres_engine_fixture,
    world_fixture,
)
from tests.arena.class_board_postgres_fixtures import World as _World
from tests.arena.class_board_postgres_fixtures import waits_for as _waits_for


@pytest.mark.asyncio
async def test_enrolment_first_then_publication_includes_the_new_member(world: _World) -> None:
    (student,) = await world.students(1, enrolled=False)
    async with world.session() as enrolling, world.session() as publishing:
        await enroll(enrolling, world.teacher, world.class_id, student)
        published = await _waits_for(enrolling, publish(publishing, world.teacher, world.class_id))
        await publishing.commit()

    assert published.recipient_ids == (student.id,)
    assert await world.pairs() == [(published.announcement.id, student.id)]


@pytest.mark.asyncio
async def test_publication_first_then_enrolment_receives_the_notice_once(world: _World) -> None:
    (student,) = await world.students(1, enrolled=False)
    async with world.session() as publishing, world.session() as enrolling:
        published = await publish(publishing, world.teacher, world.class_id, required=True)
        assert published.recipient_ids == ()
        await _waits_for(publishing, enroll(enrolling, world.teacher, world.class_id, student))
        await enrolling.commit()

    assert await world.pairs() == [(published.announcement.id, student.id)]


@pytest.mark.asyncio
async def test_removal_first_then_publication_excludes_the_removed_member(world: _World) -> None:
    stays, leaves = await world.students(2, enrolled=True)
    async with world.session() as removing, world.session() as publishing:
        await remove(removing, world.teacher, world.class_id, leaves)
        published = await _waits_for(removing, publish(publishing, world.teacher, world.class_id))
        await publishing.commit()

    assert published.recipient_ids == (stays.id,)


@pytest.mark.asyncio
async def test_publication_first_then_removal_keeps_the_recipient(world: _World) -> None:
    (student,) = await world.students(1, enrolled=True)
    async with world.session() as publishing, world.session() as removing:
        published = await publish(publishing, world.teacher, world.class_id, required=True)
        await _waits_for(publishing, remove(removing, world.teacher, world.class_id, student))
        await removing.commit()

    assert await world.pairs() == [(published.announcement.id, student.id)]


@pytest.mark.asyncio
async def test_racing_enrolments_and_publications_lose_and_duplicate_nothing(world: _World) -> None:
    students = await world.students(6, enrolled=False)

    async def enrol_one(student: ArenaUser) -> None:
        async with world.session() as session:
            await enroll(session, world.teacher, world.class_id, student)
            await session.commit()

    async def publish_one(index: int) -> None:
        async with world.session() as session:
            await publish(session, world.teacher, world.class_id, title=f"Race {index}", required=index % 2 == 0)
            await session.commit()

    await asyncio.gather(*(enrol_one(student) for student in students), *(publish_one(index) for index in range(5)))

    pairs = await world.pairs()
    expected = {(notice_id, student.id) for notice_id in await world.notice_ids() for student in students}
    assert len(pairs) == len(expected) == 30
    assert set(pairs) == expected


@pytest.mark.asyncio
async def test_failed_publication_leaves_no_notice_and_no_recipient(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.students(3, enrolled=True)
    real = arena_class_board_recipient_service.lock_existing_users

    async def _fail_after_locking(session: AsyncSession, user_ids: Any) -> list[str]:
        await real(session, user_ids)
        raise RuntimeError("crash after the notice was inserted")

    async with world.session() as session:
        monkeypatch.setattr(arena_class_board_recipient_service, "lock_existing_users", _fail_after_locking)
        with pytest.raises(RuntimeError):
            await publish(session, world.teacher, world.class_id)
        await session.rollback()
    monkeypatch.undo()

    assert await world.notice_ids() == [] and await world.pairs() == []
    # The lock died with the transaction: the next publication goes through.
    async with world.session() as session:
        published = await publish(session, world.teacher, world.class_id)
        await session.commit()
    assert len(published.recipient_ids) == 3


@pytest.mark.asyncio
async def test_publication_waits_for_an_account_deletion_and_skips_the_deleted_recipient(world: _World) -> None:
    stays, deleted = await world.students(2, enrolled=True)
    async with world.session() as deleting, world.session() as publishing:
        await delete_account(deleting, admin_id=world.admin.id, user_id=deleted.id)
        published = await _waits_for(deleting, publish(publishing, world.admin, world.class_id))
        await publishing.commit()

    # No foreign-key failure: the publication simply left the deleted account out.
    assert published.recipient_ids == (stays.id,)
    assert await world.pairs() == [(published.announcement.id, stays.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["enrol", "remove", "approve"])
async def test_membership_change_waits_for_the_account_lock_before_writing(world: _World, path: str) -> None:
    """A deletion that already holds the account must never wait on a membership write.

    The student is a member since today, so a same-day change updates the
    existing membership row. Were that update flushed before the account lock,
    the deletion's cascade would wait on the row while the change waits on the
    account: a deadlock. Locking the account first makes the change wait holding
    nothing the deletion needs, and then report the account as gone.
    """
    (student,) = await world.students(1, enrolled=path != "approve")
    request_id = ""
    if path == "approve":
        async with world.session() as session:
            await session.execute(
                arena_classes.update().where(arena_classes.c.id == world.class_id).values(allow_self_registration=True)
            )
            request = await arena_class_membership_service.request_registration(
                session, user_id=student.id, class_id=world.class_id
            )
            request_id = request.id
            await session.commit()

    async def change(session: AsyncSession) -> None:
        if path == "enrol":
            await enroll(session, world.teacher, world.class_id, student)
        elif path == "remove":
            await remove(session, world.teacher, world.class_id, student)
        else:
            await arena_class_membership_service.decide_registration(
                session,
                actor_id=world.teacher.id,
                actor_role=world.teacher.role,
                request_id=request_id,
                approve=True,
                on_date=TODAY,
            )

    async with world.session() as deleting, world.session() as changing:
        assert await lock_arena_user(deleting, student.id) == student.id
        pending = asyncio.ensure_future(change(changing))
        await asyncio.sleep(WAIT)
        assert not pending.done(), "the membership change did not wait for the account lock"
        # The cascade inside the deletion must go through while the change is still waiting.
        await asyncio.wait_for(delete_account(deleting, admin_id=world.admin.id, user_id=student.id), timeout=10)
        await deleting.commit()
        with pytest.raises(ArenaClassValidationError, match="Unknown user"):
            await asyncio.wait_for(pending, timeout=10)
        await changing.rollback()

    assert await world.pairs() == []


@pytest.mark.asyncio
async def test_account_deletion_removes_recipient_rows_and_keeps_the_authors_notices(world: _World) -> None:
    stays, leaves = await world.students(2, enrolled=True)
    async with world.session() as session:
        replacement = await world.user(session, ArenaRole.ARENA_JUDGE)
        by_teacher = (await publish(session, world.teacher, world.class_id, required=True)).announcement
        await session.commit()
    author_label = world.teacher.nome

    async with world.session() as session:
        await delete_account(session, admin_id=world.admin.id, user_id=leaves.id)
        await session.commit()
    async with world.session() as session:
        await delete_account(
            session, admin_id=world.admin.id, user_id=world.teacher.id, class_teacher_id=replacement.id
        )
        await session.commit()

    assert await world.pairs() == [(by_teacher.id, stays.id)]
    async with world.session() as session:
        stored = (
            (
                await session.execute(
                    select(arena_class_announcements).where(arena_class_announcements.c.id == by_teacher.id)
                )
            )
            .mappings()
            .one()
        )
        assert (stored["published_by_id"], stored["published_by_label"]) == (world.teacher.id, author_label)
        assert (
            await session.scalar(
                select(func.count()).select_from(arena_users).where(arena_users.c.id == world.teacher.id)
            )
            == 0
        )
        # The class changed hands with the deletion; the new teacher publishes to the same board.
        later = await publish(session, replacement, world.class_id)
        await session.commit()
    assert later.recipient_ids == (stays.id,)


@pytest.mark.asyncio
async def test_teacher_transfer_refuses_the_former_teacher_and_keeps_earlier_notices(world: _World) -> None:
    (student,) = await world.students(1, enrolled=True)
    async with world.session() as session:
        successor = await world.user(session, ArenaRole.ARENA_JUDGE)
        await session.commit()

    async with world.session() as transferring, world.session() as publishing:
        current = await transferring.get(arena_class_service.ArenaClass, world.class_id)
        assert current is not None
        await arena_class_service.update_class(
            transferring,
            actor_id=world.admin.id,
            actor_role=ArenaRole.ARENA_ADMIN,
            class_id=world.class_id,
            name=current.name,
            starts_on=current.starts_on,
            finishes_on=current.finishes_on,
            allow_self_registration=current.allow_self_registration,
            teacher_id=successor.id,
            today=TODAY,
        )
        # The transfer is not committed yet: the current teacher still publishes, validly.
        before = await publish(publishing, world.teacher, world.class_id, title="Before the transfer")
        await publishing.commit()
        await transferring.commit()

    async with world.session() as session:
        with pytest.raises(ArenaClassPermissionError):
            await publish(session, world.teacher, world.class_id, title="After the transfer")
        await session.rollback()
        after = await publish(session, successor, world.class_id, title="By the successor")
        await session.commit()

    assert before.recipient_ids == after.recipient_ids == (student.id,)
    assert sorted(await world.notice_ids()) == sorted([before.announcement.id, after.announcement.id])


@pytest.mark.asyncio
async def test_racing_first_views_keep_the_first_timestamp_and_one_row(world: _World) -> None:
    """RF-04/RT-03 (#291): the second writer waits, re-checks and changes nothing."""
    (student,) = await world.students(1, enrolled=True)
    async with world.session() as session:
        notice = (await publish(session, world.teacher, world.class_id)).announcement
        await session.commit()
    first_at = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    mark = arena_class_board_view_service.mark_first_viewed

    async with world.session() as first, world.session() as second:
        assert await mark(first, announcement_id=notice.id, user_id=student.id, viewed_at=first_at)
        late = mark(second, announcement_id=notice.id, user_id=student.id, viewed_at=first_at + timedelta(minutes=5))
        assert await _waits_for(first, late) is False
        await second.commit()

    async with world.session() as session:
        rows = await recipients(session, notice.id)
    assert list(rows) == [student.id] and rows[student.id]["first_viewed_at"] == first_at


@pytest.mark.asyncio
async def test_a_view_racing_an_acknowledgment_keeps_both_timestamps(world: _World) -> None:
    """RF-04/RT-03 (#291): neither write on the same row loses the other's column."""
    (student,) = await world.students(1, enrolled=True)
    async with world.session() as session:
        notice = (await publish(session, world.teacher, world.class_id, required=True)).announcement
        await session.commit()
    acknowledged_at = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    viewed_at = acknowledged_at + timedelta(seconds=1)

    async with world.session() as acknowledging, world.session() as viewing:
        # The acknowledgment service belongs to #292; its write is a stamp on this row.
        await stamp(acknowledging, notice.id, student.id, acknowledged_at=acknowledged_at)
        view = arena_class_board_view_service.mark_first_viewed(
            viewing, announcement_id=notice.id, user_id=student.id, viewed_at=viewed_at
        )
        assert await _waits_for(acknowledging, view) is True
        await viewing.commit()

    async with world.session() as session:
        row = (await recipients(session, notice.id))[student.id]
    assert (row["first_viewed_at"], row["acknowledged_at"]) == (viewed_at, acknowledged_at)


@pytest.mark.asyncio
async def test_a_deleted_account_leaves_the_tracking_of_a_notice(world: _World) -> None:
    """RF-05/RT-02 (#291): tracking follows the account-deletion cascade of the recipients."""
    stays, deleted = await world.students(2, enrolled=True)
    async with world.session() as session:
        notice = (await publish(session, world.teacher, world.class_id)).announcement
        for student in (stays, deleted):
            assert await arena_class_board_view_service.mark_first_viewed(
                session, announcement_id=notice.id, user_id=student.id, viewed_at=datetime.now(UTC)
            )
        await session.commit()

    async with world.session() as session:
        await delete_account(session, admin_id=world.admin.id, user_id=deleted.id)
        await session.commit()

    async with world.session() as session:
        totals = await arena_class_board_tracking_service.get_tracking_totals(
            session, announcement_id=notice.id, class_id=world.class_id
        )
        counts = await arena_class_board_tracking_service.count_views_for_announcements(session, [notice.id])
    assert (totals.recipients, totals.viewed, totals.active, totals.removed) == (1, 1, 1, 0)
    assert (counts[notice.id].recipients, counts[notice.id].viewed) == (1, 1)
