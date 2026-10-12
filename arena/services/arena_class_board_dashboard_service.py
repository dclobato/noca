#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Recent notices from enrolled or owned classes, without recording views."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_class_announcements, arena_classes
from shared.services.arena_query_helpers import active_class_members_subquery


@dataclass(frozen=True, slots=True)
class DashboardClassAnnouncement:
    """The newest recent notice of one class the user belongs to or owns."""

    id: str
    class_id: str
    class_name: str
    title: str
    published_at: datetime


async def list_latest_class_announcements(
    session: AsyncSession, *, user_id: str, since: datetime
) -> list[DashboardClassAnnouncement]:
    """Return each enrolled or owned class's newest recent notice, newest first.

    Classes qualify through active membership or current ownership, independently
    of class dates or administrative access. Reading and acknowledgment state do
    not filter notices, and this query never changes either state.

    Args:
        session: Active database session.
        user_id: Authenticated user whose active memberships or ownership qualify classes.
        since: Inclusive oldest publication time to show.

    Returns:
        list[DashboardClassAnnouncement]: At most one notice per qualifying
        class, ordered by publication time and then notice id, both descending.
    """
    notices = arena_class_announcements
    active = active_class_members_subquery().subquery()
    is_member = (
        select(active.c.class_id).where(active.c.class_id == arena_classes.c.id, active.c.user_id == user_id).exists()
    )
    ranked = (
        select(
            notices.c.id,
            notices.c.class_id,
            arena_classes.c.name.label("class_name"),
            notices.c.title,
            notices.c.published_at,
            func.row_number()
            .over(partition_by=notices.c.class_id, order_by=(notices.c.published_at.desc(), notices.c.id.desc()))
            .label("position"),
        )
        .select_from(notices.join(arena_classes, arena_classes.c.id == notices.c.class_id))
        .where(
            or_(arena_classes.c.teacher_id == user_id, is_member),
            notices.c.published_at >= since,
        )
        .subquery()
    )
    rows = (
        await session.execute(
            select(ranked).where(ranked.c.position == 1).order_by(ranked.c.published_at.desc(), ranked.c.id.desc())
        )
    ).all()
    return [
        DashboardClassAnnouncement(
            id=row.id,
            class_id=row.class_id,
            class_name=row.class_name,
            title=row.title,
            published_at=row.published_at,
        )
        for row in rows
    ]
