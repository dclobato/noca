#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""First view of a class notice by one of its recipients.

A view is the first time the body of a notice was shown to a student it is
addressed to. It is stored once, in ``first_viewed_at`` of the recipient row,
and exists only so the teacher can follow the reach of a notice: nothing is
allowed or refused because of it.

Two layers live here. :func:`mark_first_viewed` is the guarantee itself: one
conditional ``UPDATE`` that stamps the row only while it has no first view. It
never inserts, so reading cannot create a recipient, and it knows nothing about
roles. The acknowledgment of a compulsory notice calls it too, with the
acknowledgment instant, because acknowledging implies having viewed.
:func:`record_first_view` adds the rule of who is recorded and is what the
notice page and the view endpoint call.

**Who is recorded.** Only students. An Arena admin and the current teacher of
the class are never recorded, even when they hold a recipient row of their own
(an admin enrolled as a student, a teacher who once was a student of the
class): tracking is about the students of the class. A judge enrolled in
another teacher's class is a student there and is recorded.

**Concurrency.** PostgreSQL runs these transactions in READ COMMITTED. A second
``UPDATE`` of the same row waits for the first and then re-evaluates ``WHERE
first_viewed_at IS NULL`` against the committed row, so it changes nothing and
the first timestamp stands. The statement locks that single row and nothing
else, so it has no lock order to respect against enrolment, publication or
account deletion.

Functions never commit; the caller owns the transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_class_board_query_service import BoardAccess, ClassAnnouncementRow
from shared.db_schema.arena import arena_class_announcement_recipients
from shared.enumerations import ArenaRole


async def mark_first_viewed(
    session: AsyncSession,
    *,
    announcement_id: str,
    user_id: str,
    viewed_at: datetime,
) -> bool:
    """Stamp the first view of a recipient row that has none yet.

    Args:
        session: Session running the caller's transaction.
        announcement_id: Notice of the recipient row.
        user_id: User of the recipient row.
        viewed_at: Instant stored as the first view.

    Returns:
        bool: ``True`` when the row was stamped now; ``False`` when it already
        had a first view or the user is not a recipient of the notice.
    """
    table = arena_class_announcement_recipients
    result = await session.execute(
        update(table)
        .where(
            table.c.announcement_id == announcement_id,
            table.c.user_id == user_id,
            table.c.first_viewed_at.is_(None),
        )
        .values(first_viewed_at=viewed_at)
    )
    return bool(cast(CursorResult[Any], result).rowcount)


def can_record_view(*, teacher_id: str, user_id: str, user_role: ArenaRole, access: BoardAccess) -> bool:
    """Return whether a read by this user counts as a student's view.

    Args:
        teacher_id: Current teacher of the notice's class.
        user_id: Reader.
        user_role: Reader's role.
        access: How the reader reaches the notice, as resolved by the query service.

    Returns:
        bool: ``False`` for an admin, the current teacher, and anyone who may
        not read the notice.
    """
    if access == BoardAccess.NONE:
        return False
    return user_role != ArenaRole.ARENA_ADMIN and user_id != teacher_id


async def record_first_view(
    session: AsyncSession,
    *,
    announcement: ClassAnnouncementRow,
    teacher_id: str,
    user_id: str,
    user_role: ArenaRole,
    access: BoardAccess,
    viewed_at: datetime | None = None,
) -> bool:
    """Record that the body of a notice was shown to the user, if that counts.

    The caller resolves ``access`` first; a reader with ``BoardAccess.NONE`` is
    never recorded. Repeating the call keeps the first timestamp.

    Args:
        session: Session running the caller's transaction.
        announcement: The notice, already checked to belong to its class.
        teacher_id: Current teacher of the notice's class.
        user_id: Reader; always the authenticated user of the request.
        user_role: Reader's role.
        access: Result of ``resolve_notice_access`` for this reader.
        viewed_at: Instant of the view; now when omitted.

    Returns:
        bool: ``True`` when a first view was stored by this call.
    """
    if not can_record_view(teacher_id=teacher_id, user_id=user_id, user_role=user_role, access=access):
        return False
    return await mark_first_viewed(
        session,
        announcement_id=announcement.id,
        user_id=user_id,
        viewed_at=viewed_at or datetime.now(UTC),
    )
