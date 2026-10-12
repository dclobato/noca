#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-notice tracking of a class board: who viewed and who acknowledged.

Tracking is restricted data: only the current teacher of the class and an Arena
admin may read it. The functions here take no actor; the route authorizes first
(``require_problem_set_manager``) and checks that the notice belongs to the
class.

Everything is computed from the materialized recipient rows, never from the
membership history. A student enrolled after the publication is therefore part
of the tracking of the earlier notices, and a removed student stays in it,
flagged as removed. Deleting an account removes its rows by cascade, so that
student leaves the list and the totals.

Viewing and acknowledging are separate facts with separate timestamps. The
acknowledgment figures only mean something for a compulsory notice.

Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Table, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_class_announcement_recipients, arena_users
from shared.services.arena_query_helpers import active_class_members_subquery


@dataclass(frozen=True, slots=True)
class NoticeViewCount:
    """How many recipients a notice has and how many of them viewed it."""

    recipients: int = 0
    viewed: int = 0


@dataclass(frozen=True, slots=True)
class NoticeTrackingTotals:
    """Totals over every recipient of one notice."""

    recipients: int
    viewed: int
    acknowledged: int
    active: int

    @property
    def not_viewed(self) -> int:
        """Recipients without a first view."""
        return self.recipients - self.viewed

    @property
    def not_acknowledged(self) -> int:
        """Recipients without an acknowledgment; meaningful for compulsory notices."""
        return self.recipients - self.acknowledged

    @property
    def removed(self) -> int:
        """Recipients who are no longer active members of the class."""
        return self.recipients - self.active


@dataclass(frozen=True, slots=True)
class NoticeRecipientRow:
    """One recipient of a notice as the tracking section shows it."""

    user_id: str
    name: str
    email: str
    is_active: bool
    added_at: datetime
    first_viewed_at: datetime | None
    acknowledged_at: datetime | None


def _is_member_of(active: Subquery, recipients: Table, class_id: str) -> ColumnElement[bool]:
    """Join condition matching a recipient with their active membership in the class."""
    return and_(active.c.user_id == recipients.c.user_id, active.c.class_id == class_id)


async def count_views_for_announcements(
    session: AsyncSession,
    announcement_ids: Sequence[str],
) -> dict[str, NoticeViewCount]:
    """Return the recipient and view counts of several notices with one query.

    Args:
        session: Active database session.
        announcement_ids: Notices of one page of the management list.

    Returns:
        dict[str, NoticeViewCount]: One entry per requested id; a notice
        without recipients maps to zero counts.
    """
    counts = {announcement_id: NoticeViewCount() for announcement_id in announcement_ids}
    if not counts:
        return counts
    table = arena_class_announcement_recipients
    rows = await session.execute(
        select(table.c.announcement_id, func.count(), func.count(table.c.first_viewed_at))
        .where(table.c.announcement_id.in_(list(counts)))
        .group_by(table.c.announcement_id)
    )
    for announcement_id, recipients, viewed in rows:
        counts[announcement_id] = NoticeViewCount(recipients=int(recipients), viewed=int(viewed))
    return counts


async def get_tracking_totals(session: AsyncSession, *, announcement_id: str, class_id: str) -> NoticeTrackingTotals:
    """Return the totals of one notice over all its recipients.

    Args:
        session: Active database session.
        announcement_id: Notice being tracked.
        class_id: Class of the notice, used to tell active members from removed ones.

    Returns:
        NoticeTrackingTotals: Recipients, views, acknowledgments and active members.
    """
    table = arena_class_announcement_recipients
    active = active_class_members_subquery().subquery()
    row = (
        await session.execute(
            select(
                func.count(),
                func.count(table.c.first_viewed_at),
                func.count(table.c.acknowledged_at),
                func.count(active.c.user_id),
            )
            .select_from(table.outerjoin(active, _is_member_of(active, table, class_id)))
            .where(table.c.announcement_id == announcement_id)
        )
    ).one()
    return NoticeTrackingTotals(
        recipients=int(row[0]), viewed=int(row[1]), acknowledged=int(row[2]), active=int(row[3])
    )


async def list_recipients(
    session: AsyncSession,
    *,
    announcement_id: str,
    class_id: str,
) -> list[NoticeRecipientRow]:
    """List all recipients of a notice by name, ties broken by user id.

    Args:
        session: Active database session.
        announcement_id: Notice being tracked.
        class_id: Class of the notice, used to tell active members from removed ones.

    Returns:
        list[NoticeRecipientRow]: All recipients, without pagination.
    """
    table = arena_class_announcement_recipients
    active = active_class_members_subquery().subquery()
    rows = (
        await session.execute(
            select(
                arena_users.c.id,
                arena_users.c.nome,
                arena_users.c.email_normalizado,
                active.c.user_id.is_not(None).label("is_active"),
                table.c.added_at,
                table.c.first_viewed_at,
                table.c.acknowledged_at,
            )
            .select_from(
                table.join(arena_users, arena_users.c.id == table.c.user_id).outerjoin(
                    active, _is_member_of(active, table, class_id)
                )
            )
            .where(table.c.announcement_id == announcement_id)
            .order_by(func.lower(arena_users.c.nome), arena_users.c.id)
        )
    ).all()
    return [
        NoticeRecipientRow(
            user_id=row.id,
            name=row.nome,
            email=row.email_normalizado,
            is_active=bool(row.is_active),
            added_at=row.added_at,
            first_viewed_at=row.first_viewed_at,
            acknowledged_at=row.acknowledged_at,
        )
        for row in rows
    ]
