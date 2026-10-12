#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Compulsory class notices a user still owes, and their explicit acknowledgment.

Both functions work on the caller's own rows of
``arena_class_announcement_recipients`` and on nothing else.

**Who owes an acknowledgment.** Whoever holds a recipient row of a compulsory
notice with no acknowledgment. The row is the entitlement: it was materialized
at publication or at enrolment and survives the removal of the membership and
the end of the class, so neither is consulted here. A student enrolled after
the publication owes the earlier compulsory notices; a student who re-enters
owes only what was never acknowledged. The activation cutoff of the platform
announcements does not apply to class notices.

**Who may acknowledge.** The acknowledgment is authorized by that same row --
a compulsory notice of the class named by the caller, addressed to the caller
-- and not by the right to read the board. A former member loses the
exceptional access to the notice at the first acknowledgment; authorizing by
the row keeps a repeated submit (two tabs, a double click) a harmless success
instead of an error.

**Acknowledging implies viewing.** A row acknowledged with no first view gets
both timestamps at the same instant, through
``arena_class_board_view_service.mark_first_viewed``, so an existing first view
is never replaced. This holds for every recipient, including an admin or the
class teacher who holds a row of their own: their passive reads are not
recorded, an explicit acknowledgment is.

**Concurrency.** The acknowledgment is one conditional ``UPDATE`` of a single
row. Under READ COMMITTED a second acknowledgment of the same row waits for the
first, re-evaluates ``acknowledged_at IS NULL`` against the committed row and
changes nothing, so the first timestamp stands. Only that row is locked, so
there is no lock order to respect against enrolment, removal, publication or
account deletion.

Functions never commit; the caller owns the transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, Select, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_class_board_query_service import ClassAnnouncementRow, announcement_row
from arena.services.arena_class_board_view_service import mark_first_viewed
from shared.db_schema.arena import arena_class_announcement_recipients, arena_class_announcements, arena_classes


@dataclass(frozen=True, slots=True)
class PendingClassNotice:
    """The oldest compulsory class notice a user owes, and how many they owe in total."""

    announcement: ClassAnnouncementRow
    class_name: str
    pending_total: int


def pending_class_notices_statement(user_id: str) -> Select[Any]:
    """Build the query for the oldest pending compulsory class notice of a user.

    The filter repeats the predicate of the partial index
    ``ix_arena_class_announcement_recipients_pending`` literally: ``required``
    as a bare Boolean column and ``acknowledged_at IS NULL``. PostgreSQL only
    uses a partial index when it can prove the query implies its predicate, and
    it cannot derive ``required`` from ``required IS TRUE`` (what ``.is_(True)``
    renders), which would send every page load through the user's whole
    recipient history instead of only the outstanding rows.

    Args:
        user_id: The user whose own pending rows are read.

    Returns:
        Select[Any]: The notice columns, ``class_name`` and ``pending_total``,
        oldest first, limited to one row.
    """
    own = arena_class_announcement_recipients
    notices = arena_class_announcements
    return (
        select(
            notices,
            arena_classes.c.name.label("class_name"),
            func.count().over().label("pending_total"),
        )
        .select_from(
            own.join(notices, notices.c.id == own.c.announcement_id).join(
                arena_classes, arena_classes.c.id == notices.c.class_id
            )
        )
        .where(own.c.user_id == user_id, own.c.required, own.c.acknowledged_at.is_(None))
        .order_by(notices.c.published_at.asc(), notices.c.id.asc())
        .limit(1)
    )


async def oldest_pending_class_notice(session: AsyncSession, *, user_id: str) -> PendingClassNotice | None:
    """Return the oldest unacknowledged compulsory class notice addressed to the user.

    One query, driven by the partial index on the user's pending rows (see
    :func:`pending_class_notices_statement`); the notice and its class are
    reached by primary key. Rows of other users are never read. Nothing is
    written: asking what is pending is not viewing it.

    Args:
        session: Active database session.
        user_id: The user whose own pending rows are read.

    Returns:
        PendingClassNotice | None: The notice to show first, ordered by
        publication and then id, with the count of every pending one.
    """
    mapping = (await session.execute(pending_class_notices_statement(user_id))).mappings().first()
    if mapping is None:
        return None
    return PendingClassNotice(
        announcement=announcement_row(mapping),
        class_name=mapping["class_name"],
        pending_total=int(mapping["pending_total"]),
    )


async def acknowledge_class_notice(
    session: AsyncSession,
    *,
    class_id: str,
    announcement_id: str,
    user_id: str,
    acknowledged_at: datetime | None = None,
) -> bool:
    """Record that the user acknowledged a compulsory notice of a class.

    Idempotent: a row already acknowledged is left alone and still counts as
    success, with both of its timestamps untouched.

    Args:
        session: Session running the caller's transaction.
        class_id: Class named by the request; the notice must belong to it.
        announcement_id: Notice named by the request.
        user_id: Acknowledging user; always the authenticated user of the request.
        acknowledged_at: Instant of the acknowledgment; now when omitted.

    Returns:
        bool: ``True`` when the user holds a compulsory recipient row of that
        notice of that class (now acknowledged); ``False`` otherwise -- unknown
        notice, notice of another class, common notice, or not a recipient --
        which the route answers with ``404``.
    """
    own = arena_class_announcement_recipients
    notices = arena_class_announcements
    instant = acknowledged_at or datetime.now(UTC)
    of_the_class = select(notices.c.id).where(notices.c.id == announcement_id, notices.c.class_id == class_id)
    is_own_compulsory_row = (
        own.c.announcement_id.in_(of_the_class),
        own.c.user_id == user_id,
        own.c.required.is_(True),
    )
    result = await session.execute(
        update(own).where(*is_own_compulsory_row, own.c.acknowledged_at.is_(None)).values(acknowledged_at=instant)
    )
    if cast(CursorResult[Any], result).rowcount:
        await mark_first_viewed(session, announcement_id=announcement_id, user_id=user_id, viewed_at=instant)
        return True
    already = await session.scalar(select(own.c.user_id).where(*is_own_compulsory_row))
    return already is not None
