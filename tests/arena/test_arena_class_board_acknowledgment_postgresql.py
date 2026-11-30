#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Acknowledgment of compulsory class notices under real concurrency (issue #292).

RT-03 and RF-04: simultaneous acknowledgments and views of one recipient row
keep its uniqueness and its first timestamps, and an acknowledgment needs no
class lock, so it neither waits for nor is lost to a concurrent removal. Runs
on PostgreSQL only; see ``class_board_postgres_fixtures``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from arena.models.arena_users import ArenaUser
from arena.services import arena_class_board_view_service, arena_class_membership_service
from arena.services.arena_class_board_acknowledgment_service import (
    acknowledge_class_notice,
    oldest_pending_class_notice,
    pending_class_notices_statement,
)
from shared.db_schema.arena import arena_class_announcement_recipients, arena_class_announcements
from tests.arena.class_board_helpers import publish, recipients, remove
from tests.arena.class_board_postgres_fixtures import (  # noqa: F401 -- registers the fixtures
    World,
    postgres_engine_fixture,
    waits_for,
    world_fixture,
)

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


async def _compulsory_notice(world: World) -> tuple[ArenaUser, str]:
    """Commit one enrolled student and one compulsory notice addressed to them."""
    (student,) = await world.students(1, enrolled=True)
    async with world.session() as session:
        notice = (await publish(session, world.teacher, world.class_id, required=True)).announcement
        await session.commit()
    return student, notice.id


async def _row(world: World, notice_id: str, user_id: str) -> Any:
    """Return the committed recipient row."""
    async with world.session() as session:
        return (await recipients(session, notice_id))[user_id]


@pytest.mark.asyncio
async def test_two_acknowledgments_of_one_row_keep_the_first_timestamps(world: World) -> None:
    """RF-06/RT-03: the second submit waits, succeeds and changes nothing."""
    student, notice_id = await _compulsory_notice(world)
    target = {"class_id": world.class_id, "announcement_id": notice_id, "user_id": student.id}

    async with world.session() as first, world.session() as second:
        assert await acknowledge_class_notice(first, **target, acknowledged_at=T0)
        late = acknowledge_class_notice(second, **target, acknowledged_at=T0 + timedelta(minutes=5))
        assert await waits_for(first, late) is True
        await second.commit()

    row = await _row(world, notice_id, student.id)
    assert (row["acknowledged_at"], row["first_viewed_at"]) == (T0, T0)
    assert len([pair for pair in await world.pairs() if pair == (notice_id, student.id)]) == 1


@pytest.mark.asyncio
async def test_an_acknowledgment_waiting_for_a_view_keeps_the_earlier_view(world: World) -> None:
    """RF-04/RT-03: the view committed first stands; the acknowledgment adds only its own column."""
    student, notice_id = await _compulsory_notice(world)
    acknowledged_at = T0 + timedelta(seconds=30)

    async with world.session() as viewing, world.session() as acknowledging:
        assert await arena_class_board_view_service.mark_first_viewed(
            viewing, announcement_id=notice_id, user_id=student.id, viewed_at=T0
        )
        acknowledgment = acknowledge_class_notice(
            acknowledging,
            class_id=world.class_id,
            announcement_id=notice_id,
            user_id=student.id,
            acknowledged_at=acknowledged_at,
        )
        assert await waits_for(viewing, acknowledgment) is True
        await acknowledging.commit()

    row = await _row(world, notice_id, student.id)
    assert (row["first_viewed_at"], row["acknowledged_at"]) == (T0, acknowledged_at)


@pytest.mark.asyncio
async def test_a_view_waiting_for_an_acknowledgment_does_not_replace_its_instant(world: World) -> None:
    """RF-04/RT-03: acknowledging stamped the view; the late view call changes nothing."""
    student, notice_id = await _compulsory_notice(world)

    async with world.session() as acknowledging, world.session() as viewing:
        assert await acknowledge_class_notice(
            acknowledging,
            class_id=world.class_id,
            announcement_id=notice_id,
            user_id=student.id,
            acknowledged_at=T0,
        )
        view = arena_class_board_view_service.mark_first_viewed(
            viewing, announcement_id=notice_id, user_id=student.id, viewed_at=T0 + timedelta(seconds=30)
        )
        assert await waits_for(acknowledging, view) is False
        await viewing.commit()

    row = await _row(world, notice_id, student.id)
    assert (row["first_viewed_at"], row["acknowledged_at"]) == (T0, T0)


@pytest.mark.asyncio
async def test_an_acknowledgment_does_not_wait_for_a_removal_and_survives_it(world: World) -> None:
    """RF-03/RT-03: no class lock is needed to acknowledge; the removal keeps the row and its timestamps."""
    student, notice_id = await _compulsory_notice(world)

    async with world.session() as removing, world.session() as acknowledging:
        await remove(removing, world.teacher, world.class_id, student)
        acknowledged = await asyncio.wait_for(
            acknowledge_class_notice(
                acknowledging,
                class_id=world.class_id,
                announcement_id=notice_id,
                user_id=student.id,
                acknowledged_at=T0,
            ),
            timeout=5,
        )
        await acknowledging.commit()
        await removing.commit()

    assert acknowledged is True
    row = await _row(world, notice_id, student.id)
    assert (row["first_viewed_at"], row["acknowledged_at"]) == (T0, T0)
    async with world.session() as session:
        assert not await arena_class_membership_service.is_active_member(
            session, class_id=world.class_id, user_id=student.id
        )
        assert await oldest_pending_class_notice(session, user_id=student.id) is None


@pytest.mark.asyncio
async def test_the_pending_lookup_is_planned_on_the_pending_only_index(world: World) -> None:
    """RT-02/RT-05: the page-load query must imply the partial index predicate.

    The planner is denied sequential scans so that the choice is between an
    index on ``user_id`` (the primary key or the general per-user index) and
    the pending-only one. With a single recipient row every candidate costs the
    same, and the table's statistics, which other test workers change, broke the
    tie either way. So the student also has many settled (non-compulsory)
    notices, the case the partial index exists for, and the table is analyzed:
    a ``user_id`` index must then read and filter every one of them, while the
    partial index holds only the pending row. If the query stopped implying the
    partial index's predicate, that index would not be a candidate at all.
    """
    student, _notice_id = await _compulsory_notice(world)
    async with world.session() as session:
        settled = [str(uuid.uuid4()) for _ in range(300)]
        await session.execute(
            arena_class_announcements.insert(),
            [
                {
                    "id": notice_id,
                    "class_id": world.class_id,
                    "title": "Settled",
                    "body": "Settled notice.",
                    "published_by_id": world.teacher.id,
                    "published_by_label": world.teacher.nome,
                }
                for notice_id in settled
            ],
        )
        await session.execute(
            arena_class_announcement_recipients.insert(),
            [{"announcement_id": notice_id, "user_id": student.id, "required": False} for notice_id in settled],
        )
        await session.commit()
        await session.execute(text("ANALYZE arena_class_announcement_recipients"))
        await session.commit()
    statement = pending_class_notices_statement(student.id).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )

    async with world.session() as session:
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await session.scalars(text(f"EXPLAIN {statement}"))).all())

    assert "ix_arena_class_announcement_recipients_pending" in plan, plan
    assert "ix_arena_class_announcement_recipients_user" not in plan, plan
