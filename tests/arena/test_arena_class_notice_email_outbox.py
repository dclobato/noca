#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Publication side of the class-notice email outbox (issue #294).

Evidence for RF-07 (optional email independent of the compulsory option,
audience snapshot, no retroactive email, message with discipline, title, body
and link) and RF-08 (interval per teacher and class, admin exempt, whole
publication refused, nothing written), RT-02/RT-03 (rows written in the
publication transaction, rollback removes everything) and RT-06 (message
rendered once).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_class_board_email_outbox_service import (
    RECOVERY_CAP_SECONDS,
    ClassEmailIntervalError,
    ClassNoticeEmail,
    OutboxState,
    count_by_state,
    job_id_for,
)
from arena.services.arena_class_service import ArenaClassValidationError
from shared.db_schema.arena import (
    arena_class_announcement_email_outbox as outbox,
)
from shared.db_schema.arena import (
    arena_class_announcements,
    arena_users,
)
from shared.enumerations import ArenaRole
from shared.services.valkey_service.mail_queue import MAIL_STATE_GRACE_SECONDS
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, notice_count, publish, remove


def _email(class_name: str = "Algorithms 101", *, interval: int = 3600, ttl: int = 3600) -> ClassNoticeEmail:
    return ClassNoticeEmail(
        interval_seconds=interval,
        class_name=class_name,
        notice_url_for=lambda announcement_id: f"https://arena.test/classes/c/board/{announcement_id}",
        job_ttl_seconds=ttl,
    )


async def _rows(session: AsyncSession) -> list[Any]:
    return list((await session.execute(select(outbox).order_by(outbox.c.user_id))).mappings().all())


async def _backdate(session: AsyncSession, announcement_id: str, *, seconds: int) -> None:
    moved = datetime.now(UTC) - timedelta(seconds=seconds)
    await session.execute(
        update(arena_class_announcements)
        .where(arena_class_announcements.c.id == announcement_id)
        .values(published_at=moved)
    )


@pytest.mark.asyncio
async def test_email_is_scheduled_for_the_audience_at_publication_only(session: AsyncSession) -> None:
    """RF-07/RT-06: snapshot of active members, one rendered row each, no retroactive email."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher)
    active, removed, later = [await make_user(session, name=name) for name in ("Alan", "Barbara", "Claude")]
    await enroll(session, teacher, class_id, active, removed)
    await remove(session, teacher, class_id, removed)

    published = await publish(session, teacher, class_id, title="Exam room", body="Room **B2**.", email=_email())
    await enroll(session, teacher, class_id, later)

    rows = await _rows(session)
    notice = published.announcement
    assert [row["user_id"] for row in rows] == [active.id]
    row = rows[0]
    assert row["job_id"] == job_id_for(notice.id, active.id) == f"class-notice:{notice.id}:{active.id}"
    assert row["rate_key"] == f"class:{class_id}"
    assert (row["to_email"], row["to_name"]) == (active.email_normalizado, "Alan")
    assert row["subject"] == "[Algorithms 101] Exam room"
    assert "Hello Alan," in row["text_body"] and "Room **B2**." in row["text_body"]
    assert f"https://arena.test/classes/c/board/{notice.id}" in row["text_body"]
    assert row["state"] == OutboxState.SCHEDULED.value and row["attempts"] == 0
    assert notice.email_requested is True
    assert await count_by_state(session, notice.id) == {"scheduled": 1}


@pytest.mark.asyncio
async def test_the_stored_message_does_not_follow_later_changes_of_the_address(session: AsyncSession) -> None:
    """RT-06: retries use the snapshot even after the user's email or name changes."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session, name="Alan")
    await enroll(session, teacher, class_id, student)
    original = student.email_normalizado
    await publish(session, teacher, class_id, email=_email())

    await session.execute(
        update(arena_users)
        .where(arena_users.c.id == student.id)
        .values(email_normalizado="changed@test.example", nome="Changed")
    )

    (row,) = await _rows(session)
    assert (row["to_email"], row["to_name"]) == (original, "Alan")


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("send_email", [False, True])
async def test_the_four_option_combinations_are_independent(
    session: AsyncSession, required: bool, send_email: bool
) -> None:
    """RF-07: compulsory and email are independent; no email option, no scheduling."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    published = await publish(session, teacher, class_id, required=required, email=_email() if send_email else None)

    assert (published.announcement.required, published.announcement.email_requested) == (required, send_email)
    assert len(await _rows(session)) == (1 if send_email else 0)


@pytest.mark.asyncio
async def test_a_member_without_an_address_is_skipped_but_remains_a_recipient(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    with_address, without = await make_user(session), await make_user(session)
    await enroll(session, teacher, class_id, with_address, without)
    await session.execute(update(arena_users).where(arena_users.c.id == without.id).values(email_normalizado="  "))

    published = await publish(session, teacher, class_id, email=_email())

    assert [row["user_id"] for row in await _rows(session)] == [with_address.id]
    assert set(published.recipient_ids) == {with_address.id, without.id}


@pytest.mark.asyncio
async def test_a_class_that_finished_can_still_publish_with_email(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=20), finishes_on=TODAY - timedelta(days=1)
    )
    student = await make_user(session)
    await enroll(session, teacher, class_id, student, on=TODAY - timedelta(days=10))

    await publish(session, teacher, class_id, email=_email())

    assert len(await _rows(session)) == 1


@pytest.mark.asyncio
async def test_a_second_publication_with_email_inside_the_interval_is_refused_whole(session: AsyncSession) -> None:
    """RF-08: whole publication refused with the next instant; nothing is written."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    first = await publish(session, teacher, class_id, email=_email())
    notices, rows = await notice_count(session, class_id), len(await _rows(session))

    with pytest.raises(ClassEmailIntervalError) as refused:
        await publish(session, teacher, class_id, title="Second", email=_email())

    expected = first.announcement.published_at + timedelta(seconds=3600)
    assert abs((refused.value.next_allowed_at - expected).total_seconds()) < 1
    assert isinstance(refused.value, ArenaClassValidationError)
    assert (await notice_count(session, class_id), len(await _rows(session))) == (notices, rows)


@pytest.mark.asyncio
async def test_publishing_without_email_neither_consumes_nor_waits_for_the_window(session: AsyncSession) -> None:
    """RF-08: only a publication with email consumes the window."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await make_user(session)
    await publish(session, teacher, class_id)
    await publish(session, teacher, class_id)
    await publish(session, teacher, class_id, email=_email())
    await publish(session, teacher, class_id)

    with pytest.raises(ClassEmailIntervalError):
        await publish(session, teacher, class_id, email=_email())
    assert await notice_count(session, class_id) == 4


@pytest.mark.asyncio
async def test_the_window_reopens_once_the_interval_has_elapsed(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    first = await publish(session, teacher, class_id, email=_email())
    await _backdate(session, first.announcement.id, seconds=3601)

    await publish(session, teacher, class_id, email=_email())

    assert await notice_count(session, class_id) == 2


@pytest.mark.asyncio
async def test_windows_of_different_classes_are_independent(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_a, class_b = await make_class(session, teacher), await make_class(session, teacher)

    await publish(session, teacher, class_a, email=_email())
    await publish(session, teacher, class_b, email=_email())

    assert await notice_count(session, class_a) == await notice_count(session, class_b) == 1


@pytest.mark.asyncio
async def test_an_admin_is_exempt_from_the_interval_and_does_not_consume_the_teachers(session: AsyncSession) -> None:
    """RF-08: admin exempt; the teacher's own window is separate."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    await publish(session, admin, class_id, email=_email())
    await publish(session, admin, class_id, email=_email())
    await publish(session, teacher, class_id, email=_email())

    assert len(await _rows(session)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("T" * 250, "short"),
        ("Title", "é" * 9000),
        ("Two\nlines", "short"),
    ],
)
async def test_content_that_cannot_be_emailed_is_refused_before_anything_is_written(
    session: AsyncSession, title: str, body: str
) -> None:
    """RT-06: real payloads are rendered and validated before the first insert; no truncation."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)

    with pytest.raises(ArenaClassValidationError, match="emailed"):
        await publish(session, teacher, class_id, title=title, body=body, email=_email())

    assert await notice_count(session, class_id) == 0
    assert await _rows(session) == []
    # The same content is fine without the email option (subject limits do not apply to the board).
    if "\n" not in title:
        await publish(session, teacher, class_id, title=title[:200], body=body)


@pytest.mark.asyncio
async def test_rollback_removes_the_notice_recipients_and_outbox_together(session: AsyncSession) -> None:
    """RT-03: failure after publication reverts everything, window included."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    await session.commit()

    await publish(session, teacher, class_id, email=_email())
    await session.rollback()
    await session.refresh(teacher)

    assert await _rows(session) == []
    assert await notice_count(session, class_id) == 0
    await publish(session, teacher, class_id, email=_email())
    assert len(await _rows(session)) == 1


@pytest.mark.asyncio
async def test_recovery_window_is_the_job_ttl_capped_at_half_the_queue_grace(session: AsyncSession) -> None:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    short, long = await make_class(session, teacher), await make_class(session, teacher)
    student = await make_user(session)
    await enroll(session, teacher, short, student)
    await enroll(session, teacher, long, student)

    await publish(session, teacher, short, email=_email(ttl=600))
    await publish(session, teacher, long, email=_email(ttl=10 * MAIL_STATE_GRACE_SECONDS))

    windows = {
        row["rate_key"]: (row["recover_until"] - row["created_at"]).total_seconds() for row in await _rows(session)
    }
    assert windows[f"class:{short}"] == 600
    assert windows[f"class:{long}"] == RECOVERY_CAP_SECONDS == MAIL_STATE_GRACE_SECONDS // 2
