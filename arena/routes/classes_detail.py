#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Student-facing Arena class page: class data on top, two server-rendered tabs.

The page mirrors the tabbed management page. The active tab comes from ``tab=``
and is the only one queried and rendered. Whoever may open the page without
being allowed to read the class content (a prospective student of a class with
open self-registration) still sees both tabs, each holding only an access note.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.datastructures import URL
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.class_board_listing import board_link_params, load_board_list
from arena.routes.class_route_guards import (
    DETAIL_TABS,
    class_detail_url,
    html,
    normalize_detail_tab,
    require_user,
)
from arena.services import (
    arena_class_detail_service,
    arena_class_membership_service,
    arena_student_problem_set_service,
)
from arena.services.arena_class_service import ArenaClassNotFoundError
from arena.services.arena_problem_set_service import ArenaProblemSetPermissionError
from arena.services.pagination_service import build_pagination_params
from shared.enumerations import ArenaRole

router = APIRouter(tags=["arena-classes"])

#: The student list is not paginated on screen; this is its hard row limit.
_PROBLEM_SETS_LIMIT = 200

#: Label and icon of each tab, keyed by its ``tab=`` value.
_TAB_LABELS: dict[str, tuple[str, str]] = {
    "board": ("Notice board", "campaign"),
    "problem-sets": ("Problem sets", "assignment"),
}


async def _list_problem_sets(session: AsyncSession, *, user: ArenaUser, class_id: str) -> Any | None:
    """Return the class problem sets, or ``None`` when the service refuses the caller."""
    try:
        return await arena_student_problem_set_service.list_student_problem_sets_paginated(
            session,
            actor_id=user.id,
            actor_role=user.role,
            class_id=class_id,
            now=datetime.now(UTC),
            params=build_pagination_params(None, per_page=_PROBLEM_SETS_LIMIT),
        )
    except ArenaProblemSetPermissionError:
        return None


@router.get("/classes/{class_id}", response_class=HTMLResponse, name="arena_class_detail")
async def class_detail(
    request: Request,
    class_id: str,
    tab: str | None = None,
    page: str | None = None,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the class page on the tab named by ``tab``.

    Args:
        request: Current HTTP request.
        class_id: UUID of the ``arena_classes`` row.
        tab: Requested tab; unknown or missing values open the notice board.
        page: Page of the notice-board list; ignored by the other tab.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        Response: The rendered page, or a login redirect for guests.

    Raises:
        HTTPException: 404 when the class does not exist; 403 when the caller is
            not an admin, the class teacher or an active member and the class
            does not accept self-registration.
    """
    user_or_redirect = require_user(request, current_user)
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    user = user_or_redirect
    try:
        detail = await arena_class_detail_service.get_class_detail(session, class_id=class_id, today=date.today())
    except ArenaClassNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Class not found") from exc
    is_registered = await arena_class_membership_service.is_active_member(
        session,
        class_id=class_id,
        user_id=user.id,
    )
    can_see_content = user.role == ArenaRole.ARENA_ADMIN or detail.teacher_id == user.id or is_registered
    if not can_see_content and not detail.allow_self_registration:
        raise HTTPException(status_code=403, detail="Forbidden")

    # The tab value only ever reaches the page after this normalization.
    active_tab = normalize_detail_tab(tab)
    problem_sets = None
    board: dict[str, Any] = {}
    if active_tab == "board" and can_see_content:
        # Read-only for everyone here, the teacher and the admin included:
        # publishing belongs to the management page. Only a student has a reading
        # state of their own to show; the admin and the teacher are never recorded.
        is_student = user.role != ArenaRole.ARENA_ADMIN and detail.teacher_id != user.id
        pagination = await load_board_list(
            session, class_id=class_id, page=page, viewer_id=user.id if is_student else None
        )
        board = {
            "pagination": pagination,
            "board_link_params": board_link_params(page=pagination.page),
            "tab_url": URL(class_detail_url(request, class_id=class_id, tab="board", page=pagination.page)),
        }
    if active_tab == "problem-sets" and can_see_content:
        problem_sets = await _list_problem_sets(session, user=user, class_id=class_id)
        # A refusal by the listing service is shown as the access note, never as
        # an empty list.
        can_see_content = problem_sets is not None

    templates = request.app.state.arena_templates
    return html(
        templates.TemplateResponse(
            request,
            "classes/class_detail.html",
            {
                "current_user": user,
                "class_detail": detail,
                "is_registered": is_registered,
                "can_see_content": can_see_content,
                "active_tab": active_tab,
                "tabs": [
                    {
                        "key": key,
                        "label": _TAB_LABELS[key][0],
                        "icon": _TAB_LABELS[key][1],
                        "url": class_detail_url(request, class_id=class_id, tab=key),
                    }
                    for key in DETAIL_TABS
                ],
                "problem_sets": problem_sets,
                **board,
            },
        )
    )
