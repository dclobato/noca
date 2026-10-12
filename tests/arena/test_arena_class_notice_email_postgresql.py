#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proofs for the class-notice email outbox (issue #294, RT-03, RF-08).

SQLite has one writer and ignores advisory and row locks, so these show, with
independent connections, that the publication window is checked and consumed
atomically, that publication and the email audience order correctly against
enrolment and removal, that a failed publication leaves no trace, that
claims are disjoint between replicas, and how account deletion and teacher
transfer interact with the outbox. They skip when the ``test`` database is
unavailable or not migrated to head.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

import arena.models  # noqa: F401
from arena.services import arena_class_service
from arena.services.admin_user_deletion_service import delete_account
from arena.services.arena_class_board_email_outbox_service import ClassEmailIntervalError, ClassNoticeEmail
from arena.services.arena_class_service import ArenaClassPermissionError
from arena.services.class_notice_email_dispatcher import claim_batch
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from shared.db_schema.arena import arena_class_announcements
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, publish, remove
from tests.arena.class_board_postgres_fixtures import World as _World
from tests.arena.class_board_postgres_fixtures import (  # noqa: F401 -- registers the fixtures
    postgres_engine_fixture,
    world_fixture,
)
from tests.arena.class_board_postgres_fixtures import waits_for as _waits_for


def _email(interval: int = 3600) -> ClassNoticeEmail:
    return ClassNoticeEmail(
        interval_seconds=interval,
        class_name="Algorithms",
        notice_url_for=lambda announcement_id: f"https://arena.test/board/{announcement_id}",
        job_ttl_seconds=3600,
    )


async def _outbox(world: _World) -> list[Any]:
    async with world.session() as session:
        rows = await session.execute(
            select(outbox)
            .join(arena_class_announcements, arena_class_announcements.c.id == outbox.c.announcement_id)
            .where(arena_class_announcements.c.class_id == world.class_id)
            .order_by(outbox.c.user_id)
        )
        return list(rows.mappings().all())


@pytest.mark.asyncio
async def test_two_concurrent_publications_with_email_consume_the_window_once(world: _World) -> None:
    """RF-08: the second publisher waits for the class lock, then sees the consumed window."""
    await world.students(2, enrolled=True)
    async with world.session() as first, world.session() as second:
        await publish(first, world.teacher, world.class_id, title="First", email=_email())
        with pytest.raises(ClassEmailIntervalError):
            await _waits_for(first, publish(second, world.teacher, world.class_id, title="Second", email=_email()))
        await second.rollback()

    assert len(await world.notice_ids()) == 1
    assert len(await _outbox(world)) == 2


@pytest.mark.asyncio
async def test_enrolment_after_publication_gets_the_notice_but_no_email(world: _World) -> None:
    """RF-07/RF-03: no retroactive email when a student joins later."""
    (late,) = await world.students(1, enrolled=False)
    await world.students(1, enrolled=True)
    async with world.session() as publishing, world.session() as enrolling:
        published = await publish(publishing, world.teacher, world.class_id, email=_email())
        await _waits_for(publishing, enroll(enrolling, world.teacher, world.class_id, late))
        await enrolling.commit()

    assert late.id in {user for _notice, user in await world.pairs()}
    assert late.id not in {row["user_id"] for row in await _outbox(world)}
    assert len(await _outbox(world)) == 1 and published.announcement.email_requested


@pytest.mark.asyncio
async def test_enrolment_before_publication_is_in_the_email_audience(world: _World) -> None:
    (joining,) = await world.students(1, enrolled=False)
    async with world.session() as enrolling, world.session() as publishing:
        await enroll(enrolling, world.teacher, world.class_id, joining)
        await _waits_for(enrolling, publish(publishing, world.teacher, world.class_id, email=_email()))
        await publishing.commit()

    assert [row["user_id"] for row in await _outbox(world)] == [joining.id]


@pytest.mark.asyncio
async def test_removal_before_publication_is_out_and_after_publication_keeps_its_row(world: _World) -> None:
    gone_first, gone_after, stays = await world.students(3, enrolled=True)
    async with world.session() as removing, world.session() as publishing:
        await remove(removing, world.teacher, world.class_id, gone_first)
        await _waits_for(removing, publish(publishing, world.teacher, world.class_id, email=_email(1)))
        await publishing.commit()
    async with world.session() as publishing, world.session() as removing:
        await publish(publishing, world.admin, world.class_id, email=_email())
        await _waits_for(publishing, remove(removing, world.teacher, world.class_id, gone_after))
        await removing.commit()

    by_notice: dict[str, set[str]] = {}
    for row in await _outbox(world):
        by_notice.setdefault(row["announcement_id"], set()).add(row["user_id"])
    assert sorted(map(sorted, by_notice.values())) == sorted(
        [sorted([gone_after.id, stays.id]), sorted([gone_after.id, stays.id])]
    )
    assert all(gone_first.id not in users for users in by_notice.values())


@pytest.mark.asyncio
async def test_a_publication_that_fails_leaves_no_notice_outbox_or_consumed_window(world: _World) -> None:
    """RT-03: rollback reverts the notice, the recipients, the outbox and the window together."""
    await world.students(2, enrolled=True)
    async with world.session() as session:
        await publish(session, world.teacher, world.class_id, email=_email())
        await session.rollback()

    assert await world.notice_ids() == [] and await _outbox(world) == []
    async with world.session() as session:
        await publish(session, world.teacher, world.class_id, email=_email())
        await session.commit()
    assert len(await _outbox(world)) == 2


@pytest.mark.asyncio
async def test_deleting_an_addressee_removes_its_outbox_row_and_keeps_the_notice(world: _World) -> None:
    """RT-02: CASCADE on the user FK; the notice and the other rows are untouched."""
    stays, deleted = await world.students(2, enrolled=True)
    async with world.session() as session:
        await publish(session, world.teacher, world.class_id, email=_email())
        await session.commit()
    assert len(await _outbox(world)) == 2

    async with world.session() as session:
        await delete_account(session, admin_id=world.admin.id, user_id=deleted.id)
        await session.commit()

    assert [row["user_id"] for row in await _outbox(world)] == [stays.id]
    assert len(await world.notice_ids()) == 1


@pytest.mark.asyncio
async def test_the_author_account_can_be_deleted_while_rows_are_pending(world: _World) -> None:
    await world.students(1, enrolled=True)
    async with world.session() as session:
        author = await world.user(session, ArenaRole.ARENA_JUDGE)
        await session.commit()
    async with world.session() as session:
        await publish(session, world.admin, world.class_id, email=_email())
        await session.commit()

    async with world.session() as session:
        await delete_account(session, admin_id=world.admin.id, user_id=author.id)
        await session.commit()

    assert len(await _outbox(world)) == 1


@pytest.mark.asyncio
async def test_a_former_teacher_cannot_publish_with_email_after_a_transfer(world: _World) -> None:
    """RT-03: transfer interaction -- refusal writes nothing; the successor has its own window."""
    await world.students(1, enrolled=True)
    async with world.session() as session:
        successor = await world.user(session, ArenaRole.ARENA_JUDGE)
        await session.commit()
    async with world.session() as session:
        current = await session.get(arena_class_service.ArenaClass, world.class_id)
        assert current is not None
        await arena_class_service.update_class(
            session,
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
        await session.commit()

    async with world.session() as session:
        with pytest.raises(ArenaClassPermissionError):
            await publish(session, world.teacher, world.class_id, email=_email())
        await session.rollback()
        await publish(session, successor, world.class_id, email=_email())
        await session.commit()

    assert len(await _outbox(world)) == 1


@pytest.mark.asyncio
async def test_concurrent_claims_never_take_the_same_row(world: _World) -> None:
    """RT-06: FOR UPDATE SKIP LOCKED between replicas, even before either commits."""
    await world.students(4, enrolled=True)
    async with world.session() as session:
        await publish(session, world.teacher, world.class_id, email=_email())
        await session.commit()
    now = datetime.now(UTC)

    async with world.session() as one, world.session() as two:
        first = await claim_batch(one, worker_id="a", now=now, limit=2)
        second = await asyncio.wait_for(claim_batch(two, worker_id="b", now=now, limit=10), timeout=10)
        await one.commit()
        await two.commit()

    mine = {row.user_id for row in first}
    others = {row.user_id for row in second}
    assert len(first) == 2 and mine.isdisjoint(others)
    async with world.session() as session:
        count = await session.scalar(select(func.count()).select_from(outbox).where(outbox.c.state == "claimed"))
    assert count is not None and count >= len(mine | others)
