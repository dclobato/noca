#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Class notice board: the explicit acknowledgment of a compulsory notice.

The mandatory pop-up posts here when the notice it shows comes from a class.
The request names one notice and carries no user: only the session's user can
be affected, and only through a recipient row of their own.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.safe_redirect import same_origin_referer_path
from arena.services import (
    arena_class_board_acknowledgment_service,
    arena_class_board_query_service,
    arena_class_detail_service,
)

router = APIRouter(tags=["arena-classes"])


async def _destination(
    request: Request,
    session: AsyncSession,
    *,
    class_id: str,
    announcement_id: str,
    user: ArenaUser,
) -> str:
    """Return where to send the user after the acknowledgment.

    Normally the page the pop-up was on. The one exception is the page of the
    notice just acknowledged, opened by someone who is not a general reader of
    the board: a former member reached it only through the pending
    acknowledgment, which no longer exists, so going back would answer ``404``.
    """
    dashboard = str(request.url_for("arena_dashboard"))
    destination = same_origin_referer_path(request, fallback=dashboard)
    notice_path = request.url_for("arena_class_board_detail", class_id=class_id, announcement_id=announcement_id).path
    if urlsplit(destination).path != notice_path:
        return destination
    class_detail = await arena_class_detail_service.get_class_detail(session, class_id=class_id, today=date.today())
    if await arena_class_board_query_service.can_read_board(
        session,
        class_id=class_id,
        teacher_id=class_detail.teacher_id,
        user_id=user.id,
        user_role=user.role,
    ):
        return destination
    return dashboard


@router.post(
    "/classes/{class_id}/board/{announcement_id}/acknowledge",
    name="arena_class_board_acknowledge",
)
async def class_board_acknowledge(
    request: Request,
    class_id: str,
    announcement_id: str,
    acknowledge: str | None = Form(None),
    user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Record that the current user acknowledged a compulsory class notice.

    The checkbox value is mandatory: a submission without it is a ``400`` and
    writes nothing. The write is idempotent, so a double submit is harmless,
    also for a former member whose access to the notice ended with the first
    one. A notice never viewed gets its first view at the same instant.
    Afterwards the user goes back to the page the pop-up was on, which renders
    the next pending notice if there is one.

    Args:
        request: Current HTTP request.
        class_id: UUID of the ``arena_classes`` row.
        announcement_id: UUID of the notice; it must belong to that class.
        acknowledge: Value of the pop-up's checkbox.
        user: Authenticated Arena user, the only user this call can affect.
        session: Active database session.

    Returns:
        Response: ``303`` to the same-origin ``Referer``, or to the dashboard.

    Raises:
        HTTPException: 400 without the checkbox; 401 for guests; 404 when the
            caller holds no compulsory recipient row of that notice of that
            class -- unknown notice, another class, a common notice, a platform
            announcement id, or a notice addressed to someone else. The answer
            is the same in every case.
    """
    if acknowledge is None:
        raise HTTPException(status_code=400, detail="The acknowledgment box must be checked.")
    if not await arena_class_board_acknowledgment_service.acknowledge_class_notice(
        session, class_id=class_id, announcement_id=announcement_id, user_id=user.id
    ):
        raise HTTPException(status_code=404, detail="Notice not found")
    await session.commit()
    destination = await _destination(request, session, class_id=class_id, announcement_id=announcement_id, user=user)
    return RedirectResponse(url=destination, status_code=303)
