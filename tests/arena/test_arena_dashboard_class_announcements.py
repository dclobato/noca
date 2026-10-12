#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recent class announcements on the dashboard: membership, recency, and privacy."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_classes import ArenaClassRegistrationRequest
from arena.models.arena_users import ArenaUser
from arena.routes import root
from arena.routes.ranking import router as ranking_router
from arena.services.arena_class_board_dashboard_service import list_latest_class_announcements
from shared.db_schema.arena import arena_class_announcements, arena_classes
from shared.enumerations import ArenaClassRegistrationStatus, ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, publish, recipients, remove, stamp
from tests.arena.test_arena_class_manage_routes import _client
from tests.arena.test_arena_classes_routes import _build_app
from tests.arena.test_arena_dashboard_announcement import _publish as publish_platform_notice


async def _publish_at(
    session: AsyncSession, teacher: ArenaUser, class_id: str, published_at: datetime, *, title: str = "Notice"
) -> str:
    """Publish a class notice with an exact timestamp for recency and tie tests."""
    notice = (await publish(session, teacher, class_id, title=title)).announcement
    await session.execute(
        update(arena_class_announcements)
        .where(arena_class_announcements.c.id == notice.id)
        .values(published_at=published_at)
    )
    return notice.id


@pytest.mark.asyncio
async def test_latest_per_class_uses_deterministic_order_and_inclusive_cutoff(session: AsyncSession) -> None:
    """Only the newest notice per class survives, with a shared inclusive age window."""
    now = datetime.now(UTC)
    since = now - root.DASHBOARD_ANNOUNCEMENT_WINDOW
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    classes = [await make_class(session, teacher) for _ in range(4)]
    for class_id in classes:
        await enroll(session, teacher, class_id, student)
    await _publish_at(session, teacher, classes[0], now - timedelta(days=3))
    ties = [await _publish_at(session, teacher, classes[0], now) for _ in range(2)]
    other = await _publish_at(session, teacher, classes[1], now)
    boundary = await _publish_at(session, teacher, classes[2], since)
    await _publish_at(session, teacher, classes[3], since - timedelta(microseconds=1))

    rows = await list_latest_class_announcements(session, user_id=student.id, since=since)

    assert [row.id for row in rows] == sorted([max(ties), other], reverse=True) + [boundary]
    assert len({row.class_id for row in rows}) == 3


@pytest.mark.asyncio
async def test_only_active_memberships_qualify_independently_of_class_dates(session: AsyncSession) -> None:
    """Membership status qualifies students; owners also qualify, without date restrictions."""
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    admin, other = await make_user(session, ArenaRole.ARENA_ADMIN), await make_user(session)
    active, removed, pending, denied, private = [await make_class(session, teacher) for _ in range(5)]
    ended = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=10), finishes_on=TODAY - timedelta(days=1)
    )
    await enroll(session, teacher, active, student)
    await enroll(session, teacher, removed, student, on=TODAY - timedelta(days=1))
    await remove(session, teacher, removed, student)
    await enroll(session, teacher, private, other)
    await enroll(session, teacher, ended, student, on=TODAY - timedelta(days=5))
    for class_id, status in [
        (pending, ArenaClassRegistrationStatus.PENDING),
        (denied, ArenaClassRegistrationStatus.DENIED),
    ]:
        session.add(ArenaClassRegistrationRequest(class_id=class_id, user_id=student.id, status=status))
    for class_id in [active, removed, pending, denied, private, ended]:
        await publish(session, teacher, class_id)

    since = datetime.now(UTC) - root.DASHBOARD_ANNOUNCEMENT_WINDOW
    rows = await list_latest_class_announcements(session, user_id=student.id, since=since)

    assert {row.class_id for row in rows} == {active, ended}
    owned_rows = await list_latest_class_announcements(session, user_id=teacher.id, since=since)
    assert {row.class_id for row in owned_rows} == {active, removed, pending, denied, private, ended}
    assert await list_latest_class_announcements(session, user_id=admin.id, since=since) == []


@pytest.mark.asyncio
async def test_owner_sees_latest_notice_without_enrollment_and_only_for_owned_classes(session: AsyncSession) -> None:
    """Ownership alone qualifies empty classes and permits opening their notices."""
    teacher, other_teacher = (
        await make_user(session, ArenaRole.ARENA_JUDGE),
        await make_user(session, ArenaRole.ARENA_JUDGE),
    )
    owned, other = await make_class(session, teacher), await make_class(session, other_teacher)
    now = datetime.now(UTC)
    await _publish_at(session, teacher, owned, now - timedelta(days=2), title="Earlier owned notice")
    notice = await _publish_at(session, teacher, owned, now - timedelta(days=1), title="Latest owned notice")
    await publish(session, other_teacher, other, title="Another teacher's notice")
    assert await recipients(session, notice) == {}
    await session.commit()
    app = _build_app(session)
    app.include_router(root.router)
    app.include_router(ranking_router)

    async with _client(app, teacher) as client:
        response = await client.get("/dashboard")
        assert response.status_code == 200
        assert "New class announcements" in response.text
        assert "Latest owned notice" in response.text
        assert "Earlier owned notice" not in response.text
        assert "Another teacher&#39;s notice" not in response.text
        assert other not in response.text
        url = f"/classes/{owned}/board/{notice}"
        assert f'{url}"' in response.text
        assert (await client.get(url)).status_code == 200

    assert await recipients(session, notice) == {}


@pytest.mark.asyncio
async def test_dashboard_renders_class_notices_below_platform_news_without_recording_views(
    session: AsyncSession,
) -> None:
    """Rows link to real notices and escape titles/class names; the dashboard stays read-only."""
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, student)
    notice = await _publish_at(
        session, teacher, class_id, datetime.now(UTC) - timedelta(days=1), title="Room & timetable <update>"
    )
    other_class = await make_class(session, teacher)
    await enroll(session, teacher, other_class, student)
    other_notice = await _publish_at(
        session, teacher, other_class, datetime.now(UTC) - timedelta(days=2), title="Practice session"
    )
    await session.execute(update(arena_classes).where(arena_classes.c.id == class_id).values(name="Algorithms <A>"))
    await session.execute(
        update(arena_classes).where(arena_classes.c.id == other_class).values(name="Graph algorithms")
    )
    await publish_platform_notice(session, "Platform news")
    before = await recipients(session, notice)
    other_before = await recipients(session, other_notice)
    await session.commit()
    app = _build_app(session)
    app.include_router(root.router)
    app.include_router(ranking_router)

    async with _client(app, student) as client:
        response = await client.get("/dashboard")
        assert response.status_code == 200
        assert 'id="dashboard-class-announcements-title"' in response.text
        assert response.text.index("Platform news") < response.text.index("New class announcements")
        assert response.text.index("New class announcements") < response.text.index("Latest Problems")
        assert "Room &amp; timetable &lt;update&gt;" in response.text
        assert "(Algorithms &lt;A&gt;)" in response.text
        assert "1 day ago" in response.text
        assert "2 days ago" in response.text and "(Graph algorithms)" in response.text
        assert response.text.index("Room &amp;") < response.text.index("Practice session")
        url = f"/classes/{class_id}/board/{notice}"
        assert f'{url}"' in response.text
        assert await recipients(session, notice) == before
        assert await recipients(session, other_notice) == other_before
        assert (await client.get(url)).status_code == 200


@pytest.mark.asyncio
async def test_read_and_acknowledged_notices_remain_recent_without_platform_news(session: AsyncSession) -> None:
    """Recency, rather than read state, drives visibility even when the general banner is absent."""
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, student)
    notice = (await publish(session, teacher, class_id, title="Confirmed notice", required=True)).announcement
    now = datetime.now(UTC)
    await stamp(session, notice.id, student.id, first_viewed_at=now, acknowledged_at=now)
    await session.commit()
    app = _build_app(session)
    app.include_router(root.router)
    app.include_router(ranking_router)

    async with _client(app, student) as client:
        response = await client.get("/dashboard")

    assert "New class announcements" in response.text and "Confirmed notice" in response.text
    assert "New announcement ·" not in response.text


@pytest.mark.asyncio
async def test_guest_skips_the_private_query_and_other_users_see_no_class_notices(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private data is neither queried for guests nor rendered to unrelated users."""
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    outsider = await make_user(session)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, student)
    await publish(session, teacher, class_id, title="Private class notice")
    await session.commit()
    app = _build_app(session)
    app.include_router(root.router)
    app.include_router(ranking_router)

    async with _client(app, outsider) as client:
        outsider_response = await client.get("/dashboard")
    query = AsyncMock(side_effect=AssertionError("Guest must not query private class notices"))
    monkeypatch.setattr(root, "list_latest_class_announcements", query)
    async with _client(app) as client:
        guest_response = await client.get("/dashboard")

    query.assert_not_awaited()
    for response in [guest_response, outsider_response]:
        assert response.status_code == 200
        assert "New class announcements" not in response.text
        assert "Private class notice" not in response.text and class_id not in response.text


@pytest.mark.asyncio
async def test_old_class_notices_retire_and_empty_classes_show_no_card(session: AsyncSession) -> None:
    """A registered user with no recent class notices gets no empty dashboard card."""
    teacher, student = await make_user(session, ArenaRole.ARENA_JUDGE), await make_user(session)
    class_id, empty_class = await make_class(session, teacher), await make_class(session, teacher)
    for registered_class in [class_id, empty_class]:
        await enroll(session, teacher, registered_class, student)
    await _publish_at(
        session, teacher, class_id, datetime.now(UTC) - root.DASHBOARD_ANNOUNCEMENT_WINDOW - timedelta(hours=1)
    )
    await session.commit()
    app = _build_app(session)
    app.include_router(root.router)
    app.include_router(ranking_router)

    async with _client(app, student) as client:
        response = await client.get("/dashboard")

    assert response.status_code == 200 and "New class announcements" not in response.text
