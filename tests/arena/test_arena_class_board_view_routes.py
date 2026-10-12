#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""What records the first view of a class notice over HTTP (issue #291).

Evidence for RF-04 and RT-04: an authorized ``GET`` of the notice page records
the first view once; ``HEAD``, the two listings, the manager's tracking section and reads by
the teacher or an admin record nothing; the view endpoint for the pop-up marks
one compulsory notice for the caller only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients, remove, stamp
from tests.arena.test_arena_class_manage_routes import _client
from tests.arena.test_arena_classes_routes import _build_app


async def _setup(session: AsyncSession) -> tuple[Any, str, Any]:
    """Create a teacher, their class and one enrolled student, committed."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher, allow_self_registration=True)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    await session.commit()
    return teacher, class_id, student


async def _viewed_at(session: AsyncSession, notice_id: str, user_id: str) -> datetime | None:
    """Return the stored first view of one recipient."""
    return (await recipients(session, notice_id))[user_id]["first_viewed_at"]


@pytest.mark.asyncio
async def test_get_of_the_notice_page_records_only_the_first_view(session: AsyncSession) -> None:
    """RF-04: the first authorized GET stamps the view; repeating it keeps the timestamp."""
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id)).announcement
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"

    app = _build_app(session)
    async with _client(app, student) as client:
        assert (await client.get(url)).status_code == 200
        first = await _viewed_at(session, notice.id, student.id)
        assert (await client.get(url)).status_code == 200

    assert first is not None
    assert await _viewed_at(session, notice.id, student.id) == first
    assert len(await recipients(session, notice.id)) == 1


@pytest.mark.asyncio
async def test_head_listings_and_tracking_record_nothing(session: AsyncSession) -> None:
    """RF-04/RF-02: only showing the body counts; indicators do not alter timestamps."""
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await session.commit()

    app = _build_app(session)
    async with _client(app, student) as client:
        head = await client.head(f"/classes/{class_id}/board/{notice.id}")
        board = await client.get(f"/classes/{class_id}")
    async with _client(app, teacher) as client:
        manage = await client.get(f"/classes/{class_id}/manage?tab=board")
        tracking = await client.get(f"/classes/{class_id}/board/{notice.id}")

    # HEAD is not served for the page; it could not show a body anyway.
    assert head.status_code == 405
    assert (board.status_code, manage.status_code, tracking.status_code) == (200, 200, 200)
    row = (await recipients(session, notice.id))[student.id]
    assert row["first_viewed_at"] is None and row["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_teacher_and_admin_reads_are_not_recorded(session: AsyncSession) -> None:
    """RF-04: staff may read from either view without being counted."""
    teacher, class_id, _student = await _setup(session)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    # The admin is also a student of the class, so a recipient row exists.
    await enroll(session, teacher, class_id, admin)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"

    app = _build_app(session)
    for reader in (teacher, admin):
        async with _client(app, reader) as client:
            assert (await client.get(url)).status_code == 200
            assert (await client.get(f"{url}?origin=manage")).status_code == 200
            assert (await client.post(f"{url}/view")).status_code == 204

    rows = await recipients(session, notice.id)
    assert teacher.id not in rows
    assert all(row["first_viewed_at"] is None for row in rows.values())


@pytest.mark.asyncio
async def test_removed_student_opening_a_pending_compulsory_notice_is_recorded(session: AsyncSession) -> None:
    """RF-04/RF-03: the exceptional access records the view and survives it."""
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await remove(session, teacher, class_id, student)
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"

    app = _build_app(session)
    async with _client(app, student) as client:
        assert (await client.get(url)).status_code == 200
        # Viewed but not acknowledged: still reachable.
        assert (await client.get(url)).status_code == 200

    row = (await recipients(session, notice.id))[student.id]
    assert row["first_viewed_at"] is not None and row["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_view_endpoint_marks_one_compulsory_notice_for_the_caller_only(session: AsyncSession) -> None:
    """RF-04/RT-04: the pop-up operation is idempotent and cannot mark in bulk or for others."""
    teacher, class_id, student = await _setup(session)
    classmate = await make_user(session)
    await enroll(session, teacher, class_id, classmate)
    shown = (await publish(session, teacher, class_id, title="Shown", required=True)).announcement
    queued = (await publish(session, teacher, class_id, title="Queued", required=True)).announcement
    await session.commit()
    url = f"/classes/{class_id}/board/{shown.id}/view"
    # Attempts to widen the call are ignored: the request carries no user and no list.
    forged = {"user_id": classmate.id, "announcement_id": queued.id, "announcement_ids": [shown.id, queued.id]}

    app = _build_app(session)
    async with _client(app, student) as client:
        first_call = await client.post(url, data=forged)
        first = await _viewed_at(session, shown.id, student.id)
        second_call = await client.post(f"{url}?user_id={classmate.id}", json=forged)

    assert (first_call.status_code, first_call.content) == (204, b"")
    assert second_call.status_code == 204
    assert first is not None and await _viewed_at(session, shown.id, student.id) == first
    assert await _viewed_at(session, shown.id, classmate.id) is None
    assert all(row["first_viewed_at"] is None for row in (await recipients(session, queued.id)).values())
    assert (await recipients(session, shown.id))[student.id]["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_view_endpoint_validates_caller_notice_and_class(session: AsyncSession) -> None:
    """RT-04: guests, strangers, a wrong class and common notices are refused alike."""
    teacher, class_id, student = await _setup(session)
    other_class = await make_class(session, teacher)
    common = (await publish(session, teacher, class_id, title="Common")).announcement
    required = (await publish(session, teacher, class_id, title="Compulsory", required=True)).announcement
    outsider = await make_user(session)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)
    await session.commit()
    base = f"/classes/{class_id}/board"
    missing = "00000000-0000-0000-0000-000000000000"

    app = _build_app(session)
    async with _client(app) as client:
        assert (await client.post(f"{base}/{required.id}/view")).status_code == 401
    for stranger in (outsider, other_teacher):
        async with _client(app, stranger) as client:
            assert (await client.post(f"{base}/{required.id}/view")).status_code == 404
    async with _client(app, student) as client:
        refused = [
            await client.post(f"{base}/{common.id}/view"),  # not compulsory: never shown by the pop-up
            await client.post(f"/classes/{other_class}/board/{required.id}/view"),
            await client.post(f"/classes/{missing}/board/{required.id}/view"),
            await client.post(f"{base}/{missing}/view"),
        ]
        get_is_not_allowed = await client.get(f"{base}/{required.id}/view")

    assert [(r.status_code, r.json()) for r in refused] == [(404, {"detail": "Notice not found"})] * 4
    assert get_is_not_allowed.status_code == 405
    for notice in (common, required):
        assert await _viewed_at(session, notice.id, student.id) is None


@pytest.mark.asyncio
async def test_view_endpoint_follows_the_exceptional_access_of_a_removed_student(session: AsyncSession) -> None:
    """RT-04/RF-03: a removed student marks only a compulsory notice still pending."""
    teacher, class_id, student = await _setup(session)
    pending = (await publish(session, teacher, class_id, title="Pending", required=True)).announcement
    settled = (await publish(session, teacher, class_id, title="Settled", required=True)).announcement
    await stamp(session, settled.id, student.id, acknowledged_at=datetime.now(UTC))
    await remove(session, teacher, class_id, student)
    later = (await publish(session, teacher, class_id, title="After removal", required=True)).announcement
    await session.commit()
    base = f"/classes/{class_id}/board"

    app = _build_app(session)
    async with _client(app, student) as client:
        statuses = {
            notice.title: (await client.post(f"{base}/{notice.id}/view")).status_code
            for notice in (pending, settled, later)
        }

    assert statuses == {"Pending": 204, "Settled": 404, "After removal": 404}
    assert await _viewed_at(session, pending.id, student.id) is not None
    assert await _viewed_at(session, settled.id, student.id) is None
    assert student.id not in await recipients(session, later.id)

    # Once acknowledged, the exception ends for the endpoint too.
    await stamp(session, pending.id, student.id, acknowledged_at=datetime.now(UTC))
    await session.commit()
    async with _client(app, student) as client:
        assert (await client.post(f"{base}/{pending.id}/view")).status_code == 404
