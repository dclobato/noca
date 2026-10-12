#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The combined mandatory queue: platform announcements plus class notices (issue #292).

Covers RF-06 and RT-05: deterministic order and ties, combined total, advance,
isolation between the two sources and between users, and the platform
eligibility left as it was.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.services.arena_class_board_acknowledgment_service import acknowledge_class_notice
from arena.services.required_notice_service import NoticeOrigin, next_pending_required_notice
from shared.db_schema import announcements, arena_announcement_acknowledgments
from shared.db_schema.arena import arena_class_announcements
from shared.enumerations import AnnouncementDomain, ArenaRole
from shared.services.announcement_acknowledgment_service import acknowledge_announcement
from shared.services.announcement_service import create_announcement
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients

ACTIVATED = datetime(2026, 1, 1, tzinfo=UTC)
T0 = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


async def _student(session: AsyncSession) -> ArenaUser:
    """Create a student whose account was activated before every notice of these tests."""
    student = await make_user(session)
    student.dta_ativacao_conta = ACTIVATED
    await session.flush()
    return student


async def _platform(session: AsyncSession, title: str, at: datetime, *, notice_id: str | None = None) -> str:
    """Publish a required platform announcement dated ``at`` and return its id."""
    row = await create_announcement(
        session,
        domain=AnnouncementDomain.ARENA,
        title=title,
        body="Platform body.",
        required=True,
        published_by_id="admin-1",
        published_by_label="root@test.example",
    )
    values: dict[str, object] = {"published_at": at}
    if notice_id is not None:
        values["id"] = notice_id
    await session.execute(update(announcements).where(announcements.c.id == row.id).values(**values))
    return notice_id or row.id


async def _class_notice(session: AsyncSession, teacher: ArenaUser, class_id: str, title: str, at: datetime) -> str:
    """Publish a compulsory class notice dated ``at`` and return its id."""
    notice = (await publish(session, teacher, class_id, title=title, required=True)).announcement
    table = arena_class_announcements
    await session.execute(update(table).where(table.c.id == notice.id).values(published_at=at))
    return notice.id


async def _drain(session: AsyncSession, user: ArenaUser) -> list[tuple[str, str, int]]:
    """Acknowledge the queue one notice at a time; return (origin, title, total) in order shown."""
    shown: list[tuple[str, str, int]] = []
    while (pending := await next_pending_required_notice(session, user_id=user.id)) is not None:
        shown.append((pending.origin.value, pending.title, pending.pending_total))
        if pending.origin == NoticeOrigin.CLASS:
            assert pending.class_id is not None
            assert await acknowledge_class_notice(
                session, class_id=pending.class_id, announcement_id=pending.id, user_id=user.id
            )
        else:
            assert await acknowledge_announcement(session, user_id=user.id, announcement_id=pending.id)
    return shown


@pytest.mark.asyncio
async def test_queue_merges_several_classes_and_platform_by_publication(session: AsyncSession) -> None:
    """RF-06/RT-05: one notice at a time, oldest first, total over both sources, correct advance."""
    student = await _student(session)
    ada = await make_user(session, ArenaRole.ARENA_JUDGE)
    bob = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_a, class_b = await make_class(session, ada), await make_class(session, bob)
    await enroll(session, ada, class_a, student)
    await enroll(session, bob, class_b, student)
    await _class_notice(session, bob, class_b, "B late", T0 + timedelta(hours=4))
    await _platform(session, "Platform middle", T0 + timedelta(hours=2))
    await _class_notice(session, ada, class_a, "A first", T0)
    await _class_notice(session, bob, class_b, "B early", T0 + timedelta(hours=1))
    await _platform(session, "Platform last", T0 + timedelta(hours=9))
    await publish(session, ada, class_a, title="Common")

    head = await next_pending_required_notice(session, user_id=student.id)
    assert head is not None
    assert (head.origin, head.class_id, head.title) == (NoticeOrigin.CLASS, class_a, "A first")
    assert head.class_name is not None and head.class_name.startswith("Class ")

    assert await _drain(session, student) == [
        ("class", "A first", 5),
        ("class", "B early", 4),
        ("global", "Platform middle", 3),
        ("class", "B late", 2),
        ("global", "Platform last", 1),
    ]


@pytest.mark.asyncio
async def test_ties_go_to_the_platform_first_and_then_by_id_inside_a_source(session: AsyncSession) -> None:
    """RT-05: same instant -> origin (global before class), then id; stable across calls."""
    student = await _student(session)
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, student)
    class_ids = sorted(
        [
            await _class_notice(session, teacher, class_id, "Class one", T0),
            await _class_notice(session, teacher, class_id, "Class two", T0),
        ]
    )
    # Ids chosen to sort after any UUID, so only the origin can put them first.
    await _platform(session, "Platform z", T0, notice_id="zzzzzzzz-2")
    await _platform(session, "Platform y", T0, notice_id="zzzzzzzz-1")

    first = await next_pending_required_notice(session, user_id=student.id)
    again = await next_pending_required_notice(session, user_id=student.id)
    assert first == again

    shown = await _drain(session, student)

    assert [origin for origin, _title, _total in shown] == ["global", "global", "class", "class"]
    assert [title for _origin, title, _total in shown[:2]] == ["Platform y", "Platform z"]
    titles = dict(
        (await session.execute(select(arena_class_announcements.c.id, arena_class_announcements.c.title))).all()
    )
    assert [title for _origin, title, _total in shown[2:]] == [titles[class_ids[0]], titles[class_ids[1]]]
    assert [total for _origin, _title, total in shown] == [4, 3, 2, 1]


@pytest.mark.asyncio
async def test_platform_eligibility_is_kept_and_class_retroactivity_stays_in_its_source(
    session: AsyncSession,
) -> None:
    """RF-06: the activation cutoff still rules platform notices; it does not reach class notices."""
    student = await _student(session)
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    before_activation = ACTIVATED - timedelta(days=30)
    await _platform(session, "Before activation", before_activation)
    old_notice = await _class_notice(session, teacher, class_id, "Before enrolment", before_activation)
    await enroll(session, teacher, class_id, student)

    pending = await next_pending_required_notice(session, user_id=student.id)

    assert pending is not None
    assert (pending.origin, pending.id, pending.pending_total) == (NoticeOrigin.CLASS, old_notice, 1)

    never_activated = await make_user(session)
    await enroll(session, teacher, class_id, never_activated)
    await _platform(session, "After activation", T0)
    assert [origin for origin, _t, _n in await _drain(session, never_activated)] == ["class"]
    assert [title for _o, title, _n in await _drain(session, student)] == ["Before enrolment", "After activation"]


@pytest.mark.asyncio
async def test_acknowledging_one_source_leaves_the_other_source_and_other_users_alone(session: AsyncSession) -> None:
    """RF-06: separate storage; one user's acknowledgment is nobody else's."""
    student, classmate = await _student(session), await _student(session)
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, student, classmate)
    platform_id = await _platform(session, "Platform", T0)
    notice_id = await _class_notice(session, teacher, class_id, "Class", T0 + timedelta(hours=1))
    ledger = select(func.count()).select_from(arena_announcement_acknowledgments)

    assert await acknowledge_class_notice(session, class_id=class_id, announcement_id=notice_id, user_id=student.id)

    assert await session.scalar(ledger) == 0
    pending = await next_pending_required_notice(session, user_id=student.id)
    assert pending is not None and (pending.origin, pending.id, pending.pending_total) == (
        NoticeOrigin.GLOBAL,
        platform_id,
        1,
    )
    other = await next_pending_required_notice(session, user_id=classmate.id)
    assert other is not None and other.pending_total == 2

    assert await acknowledge_announcement(session, user_id=classmate.id, announcement_id=platform_id)

    assert await session.scalar(ledger) == 1
    rows = await recipients(session, notice_id)
    assert rows[classmate.id]["acknowledged_at"] is None and rows[student.id]["acknowledged_at"] is not None
    still = await next_pending_required_notice(session, user_id=student.id)
    assert still is not None and still.id == platform_id
    # A class notice id is not acknowledgeable through the platform ledger.
    assert not await acknowledge_announcement(session, user_id=classmate.id, announcement_id=notice_id)


@pytest.mark.asyncio
async def test_nothing_pending_answers_none(session: AsyncSession) -> None:
    """RF-06: a user with no row and no eligible platform notice has no queue."""
    student = await _student(session)
    assert await next_pending_required_notice(session, user_id=student.id) is None
