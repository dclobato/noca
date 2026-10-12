#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Listing of a class notice board, shared by the two pages that show it.

The board has no page of its own. The student class page and the class
management page each render it inside their **Notice board** tab, and both get
the list, and the parameters a row adds to the notice URL, from here.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from arena.routes.class_route_guards import ClassNavContext
from arena.services import arena_class_board_query_service
from arena.services.arena_class_board_query_service import ClassAnnouncementListRow
from arena.services.pagination_service import Pagination, build_pagination_params

#: ``origin`` value of a notice opened from the management page.
ORIGIN_MANAGE = "manage"


async def load_board_list(
    session: AsyncSession,
    *,
    class_id: str,
    page: str | None,
    viewer_id: str | None = None,
) -> Pagination[ClassAnnouncementListRow]:
    """Load one page of a class board for a viewer the caller already authorized.

    Args:
        session: Active database session.
        class_id: Class whose board is listed.
        page: Raw ``page`` value of the request.
        viewer_id: Student whose own reading state marks the rows, or ``None``.
            Listing never records a view.

    Returns:
        Pagination[ClassAnnouncementListRow]: Notices, newest first, 25 per page.
    """
    return await arena_class_board_query_service.list_class_announcements_paginated(
        session,
        class_id=class_id,
        params=build_pagination_params(page, per_page=arena_class_board_query_service.BOARD_PAGE_SIZE),
        viewer_id=viewer_id,
    )


def board_link_params(*, page: int, manage_context: ClassNavContext | None = None) -> dict[str, str]:
    """Return the query parameters a board row adds to the notice URL.

    Args:
        page: Page of the list the row is on, so the way back returns to it.
        manage_context: Navigation context of the management page; ``None`` for
            a row of the student page.

    Returns:
        dict[str, str]: Parameters remembering the view and the page of origin.
    """
    params: dict[str, str] = {}
    if manage_context is not None:
        params["origin"] = ORIGIN_MANAGE
        params.update(manage_context.back_params())
    if page > 1:
        params["page"] = str(page)
    return params
