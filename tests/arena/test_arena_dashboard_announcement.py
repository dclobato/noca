#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The dashboard's announcement banner: the newest one, only while it is recent (#271).

Announcements are rare, so an always-on banner would pin months-old news to the
top of the page. The window is what retires it, and these tests pin both sides
of it, the domain scoping, and that guests see it too.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.routes.root import DASHBOARD_ANNOUNCEMENT_WINDOW
from shared.db_schema import announcements
from shared.enumerations import AnnouncementDomain
from shared.services.announcement_service import AnnouncementRow, create_announcement, get_latest_announcement
from tests.arena.test_minor_shield_read_paths import _build_app, _get


async def _publish(
    session: AsyncSession,
    title: str,
    *,
    age: timedelta = timedelta(0),
    domain: AnnouncementDomain = AnnouncementDomain.ARENA,
) -> AnnouncementRow:
    """Publish an announcement and backdate it by *age*."""
    row = await create_announcement(
        session,
        domain=domain,
        title=title,
        body="Body.",
        required=False,
        published_by_id="admin-1",
        published_by_label="root@test.example",
    )
    await session.execute(
        update(announcements).where(announcements.c.id == row.id).values(published_at=datetime.now(UTC) - age)
    )
    await session.commit()
    return row


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_newest_announcement_inside_the_window_wins(session: AsyncSession) -> None:
    await _publish(session, "Older", age=timedelta(days=3))
    newest = await _publish(session, "Newer", age=timedelta(days=1))

    row = await get_latest_announcement(
        session, domain=AnnouncementDomain.ARENA, since=datetime.now(UTC) - timedelta(days=14)
    )

    assert row is not None
    assert row.id == newest.id


@pytest.mark.asyncio
async def test_an_announcement_older_than_the_window_is_not_returned(session: AsyncSession) -> None:
    await _publish(session, "Stale", age=timedelta(days=30))

    row = await get_latest_announcement(
        session, domain=AnnouncementDomain.ARENA, since=datetime.now(UTC) - timedelta(days=14)
    )

    assert row is None


@pytest.mark.asyncio
async def test_another_domains_announcement_is_not_returned(session: AsyncSession) -> None:
    await _publish(session, "Web only", domain=AnnouncementDomain.WEB)

    row = await get_latest_announcement(
        session, domain=AnnouncementDomain.ARENA, since=datetime.now(UTC) - timedelta(days=14)
    )

    assert row is None


# ---------------------------------------------------------------------------
# The dashboard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guests_see_a_recent_announcement_on_the_dashboard(session: AsyncSession) -> None:
    row = await _publish(session, "Kotlin 2.2 is now available", age=timedelta(days=2))

    response = await _get(_build_app(session), "/dashboard")

    assert response.status_code == 200
    assert "arena-dashboard-announcement" in response.text
    assert "Kotlin 2.2 is now available" in response.text
    assert f'/announcements/{row.id}"' in response.text
    assert 'href="http://test/announcements"' in response.text and "All announcements" in response.text


@pytest.mark.asyncio
async def test_the_banner_retires_once_the_window_has_passed(session: AsyncSession) -> None:
    await _publish(session, "Old news", age=DASHBOARD_ANNOUNCEMENT_WINDOW + timedelta(hours=1))

    response = await _get(_build_app(session), "/dashboard")

    assert response.status_code == 200
    assert "arena-dashboard-announcement" not in response.text
    assert "Old news" not in response.text


@pytest.mark.asyncio
async def test_no_announcement_means_no_banner(session: AsyncSession) -> None:
    response = await _get(_build_app(session), "/dashboard")

    assert response.status_code == 200
    assert "arena-dashboard-announcement" not in response.text
