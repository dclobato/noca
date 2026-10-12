#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Publication and reading rules of the class notice board (issue #290).

Evidence for RF-01 (permanent publication, who may publish, permanence
confirmation), RF-02 (private reading, exceptional access of a removed student)
and RT-01/RT-02/RT-04 (own tables, authorship snapshot, authorization).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_board_query_service, arena_class_board_service
from arena.services.arena_class_board_query_service import BoardAccess
from arena.services.arena_class_service import (
    ArenaClassNotFoundError,
    ArenaClassPermissionError,
    ArenaClassValidationError,
)
from arena.services.pagination_service import build_pagination_params
from shared.db_schema import announcements
from shared.db_schema.arena import arena_class_announcements
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import (
    TODAY,
    enroll,
    make_class,
    make_user,
    notice_count,
    publish,
    recipients,
    remove,
    stamp,
)


@pytest.mark.asyncio
async def test_teacher_publishes_to_active_members_only(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher)
    active, removed, outsider = [await make_user(session) for _ in range(3)]
    await enroll(session, teacher, class_id, active, removed)
    await remove(session, teacher, class_id, removed)

    published = await publish(session, teacher, class_id, title="  Exam  ", body="  Room **12**.  ")

    notice = published.announcement
    assert (notice.title, notice.body) == ("Exam", "Room **12**.")
    assert (notice.required, notice.email_requested) == (False, False)
    assert (notice.published_by_id, notice.published_by_label) == (teacher.id, "Prof. Ada")
    assert published.recipient_ids == (active.id,)
    rows = await recipients(session, notice.id)
    assert set(rows) == {active.id}
    assert outsider.id not in rows
    assert rows[active.id]["first_viewed_at"] is None and rows[active.id]["acknowledged_at"] is None
    assert rows[active.id]["required"] is False


@pytest.mark.asyncio
async def test_compulsory_flag_is_copied_into_each_recipient(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    published = await publish(session, teacher, class_id, required=True)

    assert published.announcement.required is True
    assert (await recipients(session, published.announcement.id))[student.id]["required"] is True


@pytest.mark.asyncio
async def test_admin_publishes_and_other_roles_are_refused(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)  # owning another class grants nothing here
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    assert (await publish(session, admin, class_id)).announcement.published_by_id == admin.id
    for intruder in (other_teacher, student):
        with pytest.raises(ArenaClassPermissionError):
            await publish(session, intruder, class_id)
    assert await notice_count(session, class_id) == 1


@pytest.mark.asyncio
async def test_publication_is_allowed_after_the_class_finished(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=60), finishes_on=TODAY - timedelta(days=30)
    )
    student = await make_user(session)
    await enroll(session, teacher, class_id, student, on=TODAY - timedelta(days=50))

    published = await publish(session, teacher, class_id)

    assert published.recipient_ids == (student.id,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"confirmed": False}, "permanent"),
        ({"title": "   "}, "Title is required."),
        ({"title": "x" * 257}, "longer than 256"),
        ({"body": "  "}, "Body is required."),
        ({"body": "<script>alert(1)</script>"}, ""),
    ],
)
async def test_invalid_publication_stores_nothing(
    session: AsyncSession, fields: dict[str, object], message: str
) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, await make_user(session))

    with pytest.raises(ArenaClassValidationError) as refusal:
        await publish(session, teacher, class_id, **fields)

    assert message in str(refusal.value)
    assert await notice_count(session, class_id) == 0


@pytest.mark.asyncio
async def test_unknown_class_is_reported(session: AsyncSession) -> None:
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    with pytest.raises(ArenaClassNotFoundError):
        await publish(session, admin, "00000000-0000-0000-0000-000000000000")


@pytest.mark.asyncio
async def test_class_notices_never_reach_the_platform_board(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await publish(session, teacher, class_id, required=True)

    assert await session.scalar(select(func.count()).select_from(announcements)) == 0


def test_service_offers_no_way_to_change_a_published_notice() -> None:
    public = {name for name in vars(arena_class_board_service) if not name.startswith("_")}
    assert not {name for name in public if any(verb in name for verb in ("update", "edit", "delete", "retract"))}


@pytest.mark.asyncio
async def test_listing_is_newest_first_with_id_tiebreak_and_25_per_page(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    other_class = await make_class(session, teacher)
    await publish(session, teacher, other_class, title="Elsewhere")
    same_instant = datetime(2026, 1, 1, tzinfo=UTC)
    ids = []
    for index in range(27):
        published = await publish(session, teacher, class_id, title=f"N{index:02d}")
        ids.append(published.announcement.id)
    # Three notices share one instant: the id decides, descending.
    tied = ids[:3]
    await session.execute(
        arena_class_announcements.update()
        .where(arena_class_announcements.c.id.in_(tied))
        .values(published_at=same_instant)
    )

    first = await arena_class_board_query_service.list_class_announcements_paginated(
        session, class_id=class_id, params=build_pagination_params(1, per_page=25)
    )
    last = await arena_class_board_query_service.list_class_announcements_paginated(
        session, class_id=class_id, params=build_pagination_params(99, per_page=25)
    )

    assert (first.total, first.pages, len(first.items)) == (27, 2, 25)
    listed = [row.id for row in first.items] + [row.id for row in last.items]
    assert last.page == 2 and listed[-3:] == sorted(tied, reverse=True)
    assert len(set(listed)) == 27 and "Elsewhere" not in {row.title for row in first.items + last.items}
    assert [row.title for row in first.items][0] == "N26"


@pytest.mark.asyncio
async def test_notice_is_bound_to_its_class(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    other_class = await make_class(session, teacher)
    notice = (await publish(session, teacher, class_id)).announcement

    get = arena_class_board_query_service.get_class_announcement
    found = await get(session, class_id=class_id, announcement_id=notice.id)
    assert found is not None and (found.id, found.title, found.body) == (notice.id, notice.title, notice.body)
    assert await get(session, class_id=other_class, announcement_id=notice.id) is None
    assert await get(session, class_id=class_id, announcement_id="missing") is None


@pytest.mark.asyncio
async def test_read_access_by_persona(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    member, removed, outsider = [await make_user(session) for _ in range(3)]
    await enroll(session, teacher, class_id, member, removed)
    common = (await publish(session, teacher, class_id)).announcement
    required = (await publish(session, teacher, class_id, required=True)).announcement
    await remove(session, teacher, class_id, removed)
    after_removal = (await publish(session, teacher, class_id, required=True)).announcement

    async def access(notice: object, user: object) -> BoardAccess:
        return await arena_class_board_query_service.resolve_notice_access(
            session,
            announcement=notice,  # type: ignore[arg-type]
            teacher_id=teacher.id,
            user_id=user.id,  # type: ignore[attr-defined]
            user_role=user.role,  # type: ignore[attr-defined]
        )

    for reader in (teacher, admin, member):
        assert await access(common, reader) == BoardAccess.GENERAL
    for stranger in (other_teacher, outsider):
        assert await access(required, stranger) == BoardAccess.NONE
    # Removed: only compulsory notices addressed to them and still unacknowledged.
    assert await access(common, removed) == BoardAccess.NONE
    assert await access(after_removal, removed) == BoardAccess.NONE
    assert await access(required, removed) == BoardAccess.EXCEPTIONAL
    # Having viewed it changes nothing; acknowledging ends the exception.
    await stamp(session, required.id, removed.id, first_viewed_at=datetime.now(UTC))
    assert await access(required, removed) == BoardAccess.EXCEPTIONAL
    await stamp(session, required.id, removed.id, acknowledged_at=datetime.now(UTC))
    assert await access(required, removed) == BoardAccess.NONE
