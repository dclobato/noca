#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Class notice board: the view endpoint of the mandatory-notice pop-up.

The view endpoint is the authenticated operation the mandatory-notice pop-up
calls when it actually shows the body of a compulsory class notice. It records
the first view of that one notice for the user of the session and nothing else:
the request carries no user and no list of notices.

The tracking of a notice -- who viewed it and, when it is compulsory, who
acknowledged it -- is a section of the notice page (``classes_board``), shown
only to the class teacher and admins.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.class_board_access import load_readable_notice
from arena.services import arena_class_board_view_service

router = APIRouter(tags=["arena-classes"])


@router.post(
    "/classes/{class_id}/board/{announcement_id}/view",
    status_code=204,
    name="arena_class_board_view",
)
async def class_board_view(
    class_id: str,
    announcement_id: str,
    user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Record that a compulsory class notice was shown to the current user.

    Idempotent: the first call by a student the notice is addressed to stamps
    the first view, later calls keep it. An admin and the class teacher get the
    same ``204`` and nothing is written. Only compulsory notices are accepted,
    because those are the only ones the pop-up shows; a common notice is viewed
    by opening its page.

    Args:
        class_id: UUID of the ``arena_classes`` row.
        announcement_id: UUID of the notice; it must belong to that class.
        user: Authenticated Arena user, the only user this call can affect.
        session: Active database session.

    Returns:
        Response: Empty ``204``.

    Raises:
        HTTPException: 401 for guests; 404 when the class or the notice does not
            exist, the notice belongs to another class, it is not compulsory, or
            the caller may not read it -- which includes a former member who
            already acknowledged it.
    """
    notice = await load_readable_notice(session, class_id=class_id, announcement_id=announcement_id, user=user)
    if not notice.announcement.required:
        raise HTTPException(status_code=404, detail="Notice not found")
    if await arena_class_board_view_service.record_first_view(
        session,
        announcement=notice.announcement,
        teacher_id=notice.class_detail.teacher_id,
        user_id=user.id,
        user_role=user.role,
        access=notice.access,
    ):
        await session.commit()
    return Response(status_code=204)
