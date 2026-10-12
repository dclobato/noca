#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read side of the per-class notice board: listing, one notice, and who may read.

Two kinds of reader exist. *General* readers -- an Arena admin, the current
teacher of the class, an active member -- see the whole board, including the
notices published before they joined. An *exceptional* reader is someone who is
no longer a member but still owes the acknowledgment of a compulsory notice
that was addressed to them: that person may open that one notice, never the
list, and loses the access the moment the notice is acknowledged. Having viewed
the notice changes nothing; only the acknowledgment ends the exception.

Nothing here writes: listing a board never counts as viewing it. Recording a
first view belongs to ``arena_class_board_view_service``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import RowMapping, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_membership_service
from arena.services.pagination_service import Pagination, PaginationParams, clamp_page
from shared.db_schema.arena import arena_class_announcement_recipients, arena_class_announcements
from shared.enumerations import ArenaRole

#: Fixed page size of the board, on the student page and on the management page.
BOARD_PAGE_SIZE = 25


class BoardAccess(StrEnum):
    """What a viewer may read of a class board."""

    GENERAL = "general"
    EXCEPTIONAL = "exceptional"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ClassAnnouncementListRow:
    """One line of the board listing; the body is deliberately not loaded.

    ``unviewed`` and ``unacknowledged`` describe the reader's own recipient row
    and are ``False`` when the list was loaded without a reader or the reader is
    not a recipient of the notice. ``unacknowledged`` is only set for a
    compulsory notice.
    """

    id: str
    title: str
    required: bool
    published_by_label: str
    published_at: datetime
    unviewed: bool = False
    unacknowledged: bool = False


@dataclass(frozen=True, slots=True)
class ClassAnnouncementRow:
    """One stored class notice."""

    id: str
    class_id: str
    title: str
    body: str
    required: bool
    email_requested: bool
    published_by_id: str
    published_by_label: str
    published_at: datetime


def announcement_row(mapping: RowMapping) -> ClassAnnouncementRow:
    """Build a :class:`ClassAnnouncementRow` from a Core result mapping."""
    return ClassAnnouncementRow(
        id=mapping["id"],
        class_id=mapping["class_id"],
        title=mapping["title"],
        body=mapping["body"],
        required=bool(mapping["required"]),
        email_requested=bool(mapping["email_requested"]),
        published_by_id=mapping["published_by_id"],
        published_by_label=mapping["published_by_label"],
        published_at=mapping["published_at"],
    )


async def list_class_announcements_paginated(
    session: AsyncSession,
    *,
    class_id: str,
    params: PaginationParams,
    viewer_id: str | None = None,
) -> Pagination[ClassAnnouncementListRow]:
    """List the notices of a class, newest first, ties broken by id.

    The caller authorizes the viewer first; see :func:`can_read_board`.

    Args:
        session: Active database session.
        class_id: Class whose board is listed.
        params: Requested page; a page past the end is clamped to the last one.
        viewer_id: Student whose own reading state marks each row; ``None``
            lists the board without any reading state. Only read, never written.

    Returns:
        Pagination[ClassAnnouncementListRow]: One page of the board.
    """
    table = arena_class_announcements
    own = arena_class_announcement_recipients
    total = int(await session.scalar(select(func.count()).select_from(table).where(table.c.class_id == class_id)) or 0)
    page = clamp_page(params.page, total=total, per_page=params.per_page)
    rows = (
        await session.execute(
            select(
                table.c.id,
                table.c.title,
                table.c.required,
                table.c.published_by_label,
                table.c.published_at,
                own.c.user_id.label("recipient_id"),
                own.c.first_viewed_at,
                own.c.acknowledged_at,
            )
            # Without a viewer the join matches nothing and every row is unmarked.
            .select_from(table.outerjoin(own, and_(own.c.announcement_id == table.c.id, own.c.user_id == viewer_id)))
            .where(table.c.class_id == class_id)
            .order_by(table.c.published_at.desc(), table.c.id.desc())
            .limit(params.per_page)
            .offset((page - 1) * params.per_page)
        )
    ).all()
    items = [
        ClassAnnouncementListRow(
            id=row.id,
            title=row.title,
            required=bool(row.required),
            published_by_label=row.published_by_label,
            published_at=row.published_at,
            unviewed=row.recipient_id is not None and row.first_viewed_at is None,
            unacknowledged=row.recipient_id is not None and bool(row.required) and row.acknowledged_at is None,
        )
        for row in rows
    ]
    return Pagination(items=items, page=page, per_page=params.per_page, total=total)


async def get_class_announcement(
    session: AsyncSession,
    *,
    class_id: str,
    announcement_id: str,
) -> ClassAnnouncementRow | None:
    """Return one notice only when it belongs to the given class.

    Args:
        session: Active database session.
        class_id: Class named by the request.
        announcement_id: Notice named by the request.

    Returns:
        ClassAnnouncementRow | None: The notice, or ``None`` when it does not
        exist or belongs to another class.
    """
    table = arena_class_announcements
    mapping = (
        (await session.execute(select(table).where(table.c.id == announcement_id, table.c.class_id == class_id)))
        .mappings()
        .first()
    )
    return announcement_row(mapping) if mapping is not None else None


async def can_read_board(
    session: AsyncSession,
    *,
    class_id: str,
    teacher_id: str,
    user_id: str,
    user_role: ArenaRole,
) -> bool:
    """Return whether the user is a general reader of the class board.

    Args:
        session: Active database session.
        class_id: Class whose board is being read.
        teacher_id: Current teacher of that class.
        user_id: Viewer.
        user_role: Viewer's role.

    Returns:
        bool: ``True`` for an admin, the current teacher or an active member.
    """
    if user_role == ArenaRole.ARENA_ADMIN or user_id == teacher_id:
        return True
    return await arena_class_membership_service.is_active_member(session, class_id=class_id, user_id=user_id)


async def has_pending_required_notice(session: AsyncSession, *, announcement_id: str, user_id: str) -> bool:
    """Return whether the user still owes the acknowledgment of this compulsory notice."""
    table = arena_class_announcement_recipients
    found = await session.scalar(
        select(table.c.user_id).where(
            table.c.announcement_id == announcement_id,
            table.c.user_id == user_id,
            table.c.required.is_(True),
            table.c.acknowledged_at.is_(None),
        )
    )
    return found is not None


async def resolve_notice_access(
    session: AsyncSession,
    *,
    announcement: ClassAnnouncementRow,
    teacher_id: str,
    user_id: str,
    user_role: ArenaRole,
) -> BoardAccess:
    """Decide how, if at all, the user may read one notice.

    Args:
        session: Active database session.
        announcement: The notice, already checked to belong to its class.
        teacher_id: Current teacher of the notice's class.
        user_id: Viewer.
        user_role: Viewer's role.

    Returns:
        BoardAccess: ``GENERAL`` for board readers, ``EXCEPTIONAL`` for a former
        member with this compulsory notice still unacknowledged, else ``NONE``.
    """
    if await can_read_board(
        session,
        class_id=announcement.class_id,
        teacher_id=teacher_id,
        user_id=user_id,
        user_role=user_role,
    ):
        return BoardAccess.GENERAL
    if announcement.required and await has_pending_required_notice(
        session, announcement_id=announcement.id, user_id=user_id
    ):
        return BoardAccess.EXCEPTIONAL
    return BoardAccess.NONE
