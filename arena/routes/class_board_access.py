#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Resolution of one class notice for the user asking for it.

The notice page and the view endpoint both name a class and a notice in the
URL and must answer the same way to whoever may not read that notice. They get
the class, the notice and the reader's access from here, so the check cannot
drift between them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import is_manager
from arena.services import arena_class_board_query_service, arena_class_detail_service
from arena.services.arena_class_board_query_service import BoardAccess, ClassAnnouncementRow
from arena.services.arena_class_service import ArenaClassNotFoundError
from shared.enumerations import ArenaRole


def manages_class(user: ArenaUser, teacher_id: str) -> bool:
    """Return whether the user manages the class: an admin or its teacher with a managing role."""
    return user.role == ArenaRole.ARENA_ADMIN or (is_manager(user) and user.id == teacher_id)


@dataclass(frozen=True, slots=True)
class ReadableNotice:
    """A notice the user may read, with its class and how the user reaches it."""

    class_detail: Any
    announcement: ClassAnnouncementRow
    access: BoardAccess


async def load_readable_notice(
    session: AsyncSession,
    *,
    class_id: str,
    announcement_id: str,
    user: ArenaUser,
) -> ReadableNotice:
    """Return the notice named by the URL when this user may read it.

    Args:
        session: Active database session.
        class_id: Class named by the request.
        announcement_id: Notice named by the request; it must belong to that class.
        user: Authenticated reader.

    Returns:
        ReadableNotice: The class, the notice and ``GENERAL`` or ``EXCEPTIONAL`` access.

    Raises:
        HTTPException: 404 when the class or the notice does not exist, the
            notice belongs to another class, or the user may not read it. The
            answer is the same in every case, so it never confirms that a
            notice exists.
    """
    not_found = HTTPException(status_code=404, detail="Notice not found")
    try:
        class_detail = await arena_class_detail_service.get_class_detail(session, class_id=class_id, today=date.today())
    except ArenaClassNotFoundError as exc:
        raise not_found from exc
    announcement = await arena_class_board_query_service.get_class_announcement(
        session, class_id=class_id, announcement_id=announcement_id
    )
    if announcement is None:
        raise not_found
    access = await arena_class_board_query_service.resolve_notice_access(
        session,
        announcement=announcement,
        teacher_id=class_detail.teacher_id,
        user_id=user.id,
        user_role=user.role,
    )
    if access == BoardAccess.NONE:
        raise not_found
    return ReadableNotice(class_detail=class_detail, announcement=announcement, access=access)
