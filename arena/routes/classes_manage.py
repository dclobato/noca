#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena class management page: one class, four server-rendered tabs.

The page gathers what used to be three separate screens (class data, students,
problem sets) plus the notice board. The active tab comes from ``tab=`` and is
the only one queried and rendered, so a highlighted row is always on screen and
the pagination of one list never leaks into another.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    MANAGE_TABS,
    ClassNavContext,
    class_manage_url,
    classes_manage_list_url,
    html,
    normalize_manage_tab,
    read_nav_context,
    require_problem_set_manager,
)
from arena.services import (
    arena_class_board_tracking_service,
    arena_class_detail_service,
    arena_class_query_service,
    arena_problem_set_management_service,
)
from arena.services.arena_class_service import ArenaClassNotFoundError, ArenaClassPermissionError
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
)
from arena.services.pagination_service import build_pagination_params

router = APIRouter(tags=["arena-classes"])

_ROWS_PER_PAGE = 25

#: Label and icon of each tab, keyed by its ``tab=`` value.
_TAB_LABELS: dict[str, tuple[str, str]] = {
    "details": ("Basic data", "info"),
    "board": ("Notice board", "campaign"),
    "students": ("Students", "group"),
    "problem-sets": ("Problem sets", "assignment"),
}


def _list_state(context: ClassNavContext, *, pagination: Any, sort: str, direction: str) -> ClassNavContext:
    """Replace the raw list parameters with the ones the list actually used."""
    return replace(context, page=str(pagination.page), sort=sort, direction=direction)


async def _students_tab_context(
    request: Request,
    *,
    current_user: ArenaUser,
    class_id: str,
    session: AsyncSession,
    context: ClassNavContext,
) -> dict[str, Any]:
    """Load the roster and pending requests shown by the students tab."""
    sort = arena_class_query_service.normalize_member_sort(context.sort or None)
    direction = arena_class_query_service.normalize_sort_dir(context.direction or None, "asc")
    pagination = await arena_class_detail_service.list_class_members_management_paginated(
        session,
        actor_id=current_user.id,
        actor_role=current_user.role,
        class_id=class_id,
        params=build_pagination_params(context.page or None, per_page=_ROWS_PER_PAGE),
        sort=sort,
        direction=direction,
    )
    return {
        "pagination": pagination,
        "sort": sort,
        "direction": direction,
        "list_state": _list_state(context, pagination=pagination, sort=sort, direction=direction),
        "student_autocomplete_url": str(request.url_for("arena_class_member_student_autocomplete", class_id=class_id)),
    }


async def _problem_sets_tab_context(
    *,
    current_user: ArenaUser,
    class_id: str,
    session: AsyncSession,
    context: ClassNavContext,
) -> dict[str, Any]:
    """Load the problem-set list shown by the problem-sets tab."""
    now = datetime.now(UTC)
    sort = arena_problem_set_management_service.normalize_problem_set_sort(context.sort or None, "deadline")
    direction = arena_problem_set_management_service.normalize_sort_dir(context.direction or None, "desc")
    pagination = await arena_problem_set_management_service.list_problem_sets_paginated(
        session,
        actor_id=current_user.id,
        actor_role=current_user.role,
        class_id=class_id,
        now=now,
        params=build_pagination_params(context.page or None, per_page=_ROWS_PER_PAGE),
        sort=sort,
        direction=direction,
    )
    return {
        "pagination": pagination,
        "sort": sort,
        "direction": direction,
        "list_state": _list_state(context, pagination=pagination, sort=sort, direction=direction),
        "problem_set_default_starts_on": now + timedelta(minutes=2),
    }


async def _board_tab_context(
    request: Request,
    *,
    class_id: str,
    session: AsyncSession,
    context: ClassNavContext,
) -> dict[str, Any]:
    """Load the notices shown by the notice-board tab, with how many recipients viewed each."""
    pagination = await load_board_list(session, class_id=class_id, page=context.page or None)
    view_counts = await arena_class_board_tracking_service.count_views_for_announcements(
        session, [row.id for row in pagination.items]
    )
    list_state = replace(context, page=str(pagination.page), sort="", direction="")
    return {
        "pagination": pagination,
        "view_counts": view_counts,
        "list_state": list_state,
        "board_link_params": board_link_params(page=pagination.page, manage_context=context),
        "board_new_url": URL(str(request.url_for("arena_class_board_new", class_id=class_id))).include_query_params(
            **context.back_params()
        ),
    }


async def render_class_manage_page(
    request: Request,
    *,
    current_user: ArenaUser,
    class_detail: Any,
    session: AsyncSession,
    tab: str | None,
    context: ClassNavContext,
    problem_set_form: dict[str, str] | None = None,
    problem_set_error: str | None = None,
) -> HTMLResponse:
    """Render the class management page with only the active tab loaded.

    Args:
        request: Current HTTP request.
        current_user: The teacher or admin managing the class.
        class_detail: Class detail already loaded by the authorization guard.
        session: Active database session.
        tab: Requested tab; unknown or missing values open the default tab.
        context: Navigation context of the tab list and of the parent list.
        problem_set_form: Submitted values of a refused problem-set creation,
            echoed back into the reopened creation modal.
        problem_set_error: Validation message of that refused creation.

    Returns:
        HTMLResponse: The rendered page.

    Raises:
        HTTPException: 403 or 404 when the tab's service refuses the caller.
    """
    active_tab = normalize_manage_tab(tab)
    class_id = class_detail.class_id
    tab_context: dict[str, Any] = {}
    try:
        if active_tab == "students":
            tab_context = await _students_tab_context(
                request, current_user=current_user, class_id=class_id, session=session, context=context
            )
        elif active_tab == "problem-sets":
            tab_context = await _problem_sets_tab_context(
                current_user=current_user, class_id=class_id, session=session, context=context
            )
        elif active_tab == "board":
            tab_context = await _board_tab_context(request, class_id=class_id, session=session, context=context)
    except ArenaClassNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Class not found") from exc
    except (ArenaClassPermissionError, ArenaProblemSetNotFoundError, ArenaProblemSetPermissionError) as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc

    list_state: ClassNavContext = tab_context.pop("list_state", context)
    # Tab links carry only the tab and ``back_*``: switching tabs drops the
    # pagination and ordering of the list being left.
    tab_links = ClassNavContext(
        back_page=context.back_page,
        back_search=context.back_search,
        back_sort=context.back_sort,
        back_direction=context.back_direction,
    )
    templates = request.app.state.arena_templates
    return html(
        templates.TemplateResponse(
            request,
            "classes/class_manage.html",
            {
                "current_user": current_user,
                "class_detail": class_detail,
                "active_tab": active_tab,
                "tabs": [
                    {
                        "key": key,
                        "label": _TAB_LABELS[key][0],
                        "icon": _TAB_LABELS[key][1],
                        "url": class_manage_url(request, class_id=class_id, tab=key, context=tab_links),
                    }
                    for key in MANAGE_TABS
                ],
                "back_url": classes_manage_list_url(request, context=context, class_id=class_id),
                "back_params": context.back_params(),
                "nav_params": (
                    list_state.params(active_tab)
                    if active_tab in {"students", "problem-sets"}
                    else context.back_params()
                ),
                "tab_url": URL(class_manage_url(request, class_id=class_id, tab=active_tab, context=list_state)),
                "problem_set_form": problem_set_form or {},
                "problem_set_error": problem_set_error,
                **tab_context,
            },
        )
    )


@router.get("/classes/{class_id}/manage", response_class=HTMLResponse, name="arena_class_manage")
async def class_manage(
    request: Request,
    class_id: str,
    tab: str | None = None,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the management page of one class, on the tab named by ``tab``."""
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    return await render_class_manage_page(
        request,
        current_user=user_or_redirect,
        class_detail=class_detail,
        session=session,
        tab=tab,
        context=await read_nav_context(request),
    )


def legacy_tab_redirect(request: Request, *, class_id: str, tab: str) -> RedirectResponse:
    """Redirect a retired list URL to its management tab, keeping the query.

    The ``Location`` deliberately carries no fragment: the server never sees the
    one the browser holds, and the browser re-applies it to a fragment-less
    redirect target, so row highlights from old links keep working.
    """
    params = dict(request.query_params)
    params["tab"] = tab
    target = URL(str(request.url_for("arena_class_manage", class_id=class_id))).include_query_params(**params)
    return RedirectResponse(url=str(target), status_code=303)
