#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Email option of the class-notice publication form and notice page (issue #294).

Evidence for RF-07 (option independent of the compulsory one, absolute link to
the student's detail page, nothing sent from the request), RF-08 (refusal of
the whole publication with the next permitted time, admin exempt) and RT-04
(delivery summary only for whoever manages the class).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from shared.db_schema.arena import arena_class_announcements
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import enroll, make_class, make_user, notice_count
from tests.arena.test_arena_class_manage_routes import _client
from tests.arena.test_arena_classes_routes import _build_app

VALID = {"title": "Exam room", "body": "Room **12**.", "confirm_permanent": "on"}


async def _setup(session: AsyncSession, students: int = 2) -> tuple[Any, str, list[Any]]:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher)
    members = [await make_user(session, name=f"Student {index}") for index in range(students)]
    await enroll(session, teacher, class_id, *members)
    await session.commit()
    return teacher, class_id, members


async def _rows(session: AsyncSession) -> list[Any]:
    return list((await session.execute(select(outbox).order_by(outbox.c.user_id))).mappings().all())


@pytest.mark.asyncio
async def test_publishing_with_email_schedules_one_row_per_student_and_wakes_the_dispatcher(
    session: AsyncSession,
) -> None:
    teacher, class_id, students = await _setup(session)
    app = _build_app(session)
    app.state.class_notice_email_wakeup = asyncio.Event()

    async with _client(app, teacher) as client:
        response = await client.post(
            f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False
        )

    assert response.status_code == 303
    notice = (await session.execute(select(arena_class_announcements))).mappings().one()
    assert (notice["email_requested"], notice["required"]) == (True, False)
    rows = await _rows(session)
    assert {row["user_id"] for row in rows} == {student.id for student in students}
    link = f"/classes/{class_id}/board/{notice['id']}"
    assert all(
        any(line.startswith("http") and line.endswith(link) for line in row["text_body"].splitlines()) for row in rows
    )
    assert app.state.class_notice_email_wakeup.is_set()


@pytest.mark.asyncio
async def test_publishing_without_the_option_schedules_nothing_and_does_not_wake(session: AsyncSession) -> None:
    teacher, class_id, _students = await _setup(session)
    app = _build_app(session)
    app.state.class_notice_email_wakeup = asyncio.Event()

    async with _client(app, teacher) as client:
        response = await client.post(f"/classes/{class_id}/board", data={**VALID, "required": "on"})

    assert response.status_code in (200, 303)
    assert await notice_count(session, class_id) == 1
    assert await _rows(session) == []
    assert not app.state.class_notice_email_wakeup.is_set()


@pytest.mark.asyncio
async def test_a_second_email_publication_is_refused_with_the_draft_and_the_next_time(
    session: AsyncSession,
) -> None:
    teacher, class_id, _students = await _setup(session)
    app = _build_app(session)
    app.state.class_notice_email_wakeup = asyncio.Event()
    async with _client(app, teacher) as client:
        first = await client.post(
            f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False
        )
        second = await client.post(
            f"/classes/{class_id}/board",
            data={"title": "Second try", "body": "Draft **kept**.", "confirm_permanent": "on", "send_email": "on"},
            follow_redirects=False,
        )

    assert first.status_code == 303
    assert second.status_code == 200
    assert "Publish with email again after" in second.text
    assert "Second try" in second.text and "Draft **kept**." in second.text
    assert 'name="send_email"' in second.text
    assert "checked" in second.text.split('id="announcement-send-email"')[1].split(">")[0]
    assert await notice_count(session, class_id) == 1
    assert len(await _rows(session)) == 2


@pytest.mark.asyncio
async def test_the_refusal_names_a_time_that_matches_the_configured_interval(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "CLASS_ANNOUNCEMENT_EMAIL_INTERVAL_SECONDS", 7200)
    teacher, class_id, _students = await _setup(session)
    app = _build_app(session)
    async with _client(app, teacher) as client:
        await client.post(f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False)
        published_at = await session.scalar(select(arena_class_announcements.c.published_at))
        again = await client.post(
            f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False
        )

    assert again.status_code == 200
    assert published_at is not None
    allowed = (published_at.replace(tzinfo=UTC) if published_at.tzinfo is None else published_at) + timedelta(hours=2)
    assert (
        allowed.strftime("%Y-%m-%d") in again.text or (allowed + timedelta(days=1)).strftime("%Y-%m-%d") in again.text
    )


@pytest.mark.asyncio
async def test_an_admin_publishes_with_email_repeatedly(session: AsyncSession) -> None:
    _teacher, class_id, _students = await _setup(session, students=1)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    await session.commit()
    app = _build_app(session)
    async with _client(app, admin) as client:
        for _ in range(2):
            response = await client.post(
                f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False
            )
            assert response.status_code == 303

    assert await notice_count(session, class_id) == 2
    assert len(await _rows(session)) == 2


@pytest.mark.asyncio
async def test_oversize_email_content_is_refused_with_the_draft_and_nothing_written(session: AsyncSession) -> None:
    teacher, class_id, _students = await _setup(session)
    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.post(
            f"/classes/{class_id}/board",
            data={**VALID, "body": "é" * 9000, "send_email": "on"},
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert "too long to be emailed" in response.text
    assert await notice_count(session, class_id) == 0
    assert await _rows(session) == []


@pytest.mark.asyncio
async def test_only_whoever_manages_the_class_sees_the_delivery_summary(session: AsyncSession) -> None:
    """RT-04/RF-07: queued is not worded as delivered; students never get the section."""
    teacher, class_id, students = await _setup(session)
    app = _build_app(session)
    async with _client(app, teacher) as client:
        await client.post(f"/classes/{class_id}/board", data={**VALID, "send_email": "on"}, follow_redirects=False)
        notice_id = await session.scalar(select(arena_class_announcements.c.id))
        await session.execute(update(outbox).where(outbox.c.user_id == students[0].id).values(state="enqueued"))
        await session.commit()
        managed = await client.get(f"/classes/{class_id}/board/{notice_id}?origin=manage")
    async with _client(app, students[1]) as client:
        student_view = await client.get(f"/classes/{class_id}/board/{notice_id}")

    assert managed.status_code == 200 and 'id="notice-email-status"' in managed.text
    assert "Queued for delivery" in managed.text and "This is not a delivery receipt" in managed.text
    assert "Waiting to be queued" in managed.text
    assert student_view.status_code == 200
    assert "notice-email-status" not in student_view.text
    assert "Email delivery" not in student_view.text


@pytest.mark.asyncio
async def test_a_notice_without_email_has_no_delivery_summary(session: AsyncSession) -> None:
    teacher, class_id, _students = await _setup(session)
    app = _build_app(session)
    async with _client(app, teacher) as client:
        await client.post(f"/classes/{class_id}/board", data=VALID, follow_redirects=False)
        notice_id = await session.scalar(select(arena_class_announcements.c.id))
        page = await client.get(f"/classes/{class_id}/board/{notice_id}?origin=manage")

    assert page.status_code == 200 and "notice-email-status" not in page.text
