#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared authorization guards and navigation URLs for class-scoped routes.

Every class-scoped problem-set page answers the same three questions before it
does anything: is someone logged in, may they manage Arena classes at all, and
is this particular class theirs. Each route module used to carry its own copy of
that logic, which is exactly the kind of duplication where one copy silently
drifts from the others. This module owns the single answer; route modules import
it rather than restating it.

The return-navigation builders live here for the same reason: the management
tabs, the problem-set pages and the reports hand a navigation context back and
forth (:class:`ClassNavContext`), and a page that forgets a parameter drops the
user somewhere they did not come from.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, cast
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.services import arena_class_detail_service
from arena.services.arena_class_service import ArenaClassNotFoundError
from arena.services.session_service import build_current_next_url, build_login_redirect_response
from shared.enumerations import ArenaRole

#: Roles allowed to reach any class-management page at all. Owning the specific
#: class is a separate check performed by :func:`require_problem_set_manager`.
MANAGER_ROLES = frozenset({ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_JUDGE})


def html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


def require_user(request: Request, current_user: ArenaUser | None) -> ArenaUser | RedirectResponse:
    """Return the current user, or a login redirect that returns here afterwards."""
    if current_user is None:
        return build_login_redirect_response(request, next_url=build_current_next_url(request))
    return current_user


def is_manager(user: ArenaUser) -> bool:
    """Return whether the user may manage Arena classes."""
    return user.role in MANAGER_ROLES


#: Tabs of the class management page, in display order. The first is the default.
MANAGE_TABS: tuple[str, ...] = ("details", "board", "students", "problem-sets")

#: Default ``(sort, direction)`` of each paginated tab list. A value equal to its
#: default is left out of generated URLs.
_TAB_LIST_DEFAULTS: dict[str, tuple[str, str]] = {
    "students": ("name", "asc"),
    "problem-sets": ("deadline", "desc"),
}

#: Default ``(sort, direction)`` of the parent ``/classes/manage`` list.
_PARENT_LIST_DEFAULTS: tuple[str, str] = ("name", "asc")

_NAV_FIELDS: tuple[str, ...] = (
    "page",
    "sort",
    "direction",
    "back_page",
    "back_search",
    "back_sort",
    "back_direction",
)


def normalize_manage_tab(value: str | None) -> str:
    """Return a known management tab, falling back to the default one."""
    return value if value in MANAGE_TABS else MANAGE_TABS[0]


@dataclass(frozen=True)
class ClassNavContext:
    """Navigation state carried across the class management pages.

    Two independent lists are in play. ``page``/``sort``/``direction`` belong to
    the list of the active management tab (and, on the pages reached from a
    problem set, remember where in the problem-set list the user came from).
    The ``back_*`` fields remember the state of the parent ``/classes/manage``
    list and never drive a tab list.

    The context only shapes return URLs; it grants no access to anything.
    """

    page: str = ""
    sort: str = ""
    direction: str = ""
    back_page: str = ""
    back_search: str = ""
    back_sort: str = ""
    back_direction: str = ""

    @classmethod
    def from_mapping(cls, source: Mapping[str, Any]) -> ClassNavContext:
        """Read the context from query parameters or submitted form fields."""
        values: dict[str, str] = {}
        for field in _NAV_FIELDS:
            raw = source.get(field)
            values[field] = raw.strip() if isinstance(raw, str) else ""
        return cls(**values)

    def list_params(self, tab: str = "problem-sets") -> dict[str, str]:
        """Return the non-default ``page``/``sort``/``direction`` of a tab list."""
        default_sort, default_direction = _TAB_LIST_DEFAULTS[tab]
        return _non_default(
            {"page": self.page, "sort": self.sort, "direction": self.direction},
            sort=default_sort,
            direction=default_direction,
        )

    def back_params(self) -> dict[str, str]:
        """Return the non-default ``back_*`` parameters of the parent list."""
        default_sort, default_direction = _PARENT_LIST_DEFAULTS
        params = _non_default(
            {"page": self.back_page, "sort": self.back_sort, "direction": self.back_direction},
            sort=default_sort,
            direction=default_direction,
        )
        if self.back_search:
            params["search"] = self.back_search
        return {f"back_{key}": value for key, value in params.items()}

    def params(self, tab: str = "problem-sets") -> dict[str, str]:
        """Return every non-default parameter: the tab list plus ``back_*``."""
        return {**self.list_params(tab), **self.back_params()}

    def parent_list_params(self) -> dict[str, str]:
        """Return ``back_*`` converted back into the parent list's own names."""
        return {key.removeprefix("back_"): value for key, value in self.back_params().items()}


def _non_default(values: dict[str, str], *, sort: str, direction: str) -> dict[str, str]:
    """Drop empty values and the ones equal to a list's defaults."""
    defaults = {"page": "1", "sort": sort, "direction": direction}
    return {key: value for key, value in values.items() if value and value != defaults[key]}


def _with_query(url: str, params: dict[str, str], fragment: str = "") -> str:
    """Append encoded query parameters and an optional fragment to a URL."""
    if params:
        url = f"{url}?{urlencode(params)}"
    return f"{url}#{fragment}" if fragment else url


async def read_nav_context(request: Request) -> ClassNavContext:
    """Read the navigation context: query string on GET, form fields otherwise."""
    if request.method in {"GET", "HEAD"}:
        return ClassNavContext.from_mapping(request.query_params)
    return ClassNavContext.from_mapping(await request.form())


def parent_list_context(*, page: int | str, search: str, sort: str, direction: str) -> ClassNavContext:
    """Capture the current ``/classes/manage`` list state as a ``back_*`` context."""
    return ClassNavContext(back_page=str(page), back_search=search, back_sort=sort, back_direction=direction)


def with_nav_context(url: str, context: ClassNavContext, *, fragment: str = "") -> str:
    """Append the problem-set list context and ``back_*`` to a class-scoped URL."""
    return _with_query(url, context.params("problem-sets"), fragment)


def class_manage_url(
    request: Request,
    *,
    class_id: str,
    tab: str = "details",
    context: ClassNavContext | None = None,
    fragment: str = "",
) -> str:
    """Build a class management page URL for one tab.

    Args:
        request: Current HTTP request.
        class_id: UUID of the ``arena_classes`` row.
        tab: Tab to open; unknown values fall back to the default tab.
        context: Navigation context to carry. The tab list parameters are only
            emitted for the paginated tabs; the notice board carries its page only.
        fragment: Optional row/section anchor, without the leading ``#``.

    Returns:
        str: The URL, with default-valued parameters left out.
    """
    tab = normalize_manage_tab(tab)
    context = context or ClassNavContext()
    params: dict[str, str] = {} if tab == MANAGE_TABS[0] else {"tab": tab}
    if tab in _TAB_LIST_DEFAULTS:
        params.update(context.list_params(tab))
    elif tab == "board" and context.page not in {"", "1"}:
        # The board has a fixed order, so its list carries a page and nothing else.
        params["page"] = context.page
    params.update(context.back_params())
    return _with_query(str(request.url_for("arena_class_manage", class_id=class_id)), params, fragment)


#: Tabs of the student-facing class page, in display order. The first is the
#: default. The names match the management tabs showing the same content.
DETAIL_TABS: tuple[str, ...] = ("board", "problem-sets")


def normalize_detail_tab(value: str | None) -> str:
    """Return a known class-page tab, falling back to the default one."""
    return value if value in DETAIL_TABS else DETAIL_TABS[0]


def class_detail_url(
    request: Request,
    *,
    class_id: str,
    tab: str = "board",
    page: int = 1,
    fragment: str = "",
) -> str:
    """Build a student-facing class page URL for one tab.

    Args:
        request: Current HTTP request.
        class_id: UUID of the ``arena_classes`` row.
        tab: Tab to open; unknown values fall back to the default tab.
        page: Page of the notice-board list; ignored by the other tab.
        fragment: Optional row anchor, without the leading ``#``.

    Returns:
        str: The URL, with ``tab`` left out for the default tab and ``page``
        left out for the first page.
    """
    tab = normalize_detail_tab(tab)
    params: dict[str, str] = {} if tab == DETAIL_TABS[0] else {"tab": tab}
    if tab == "board" and page > 1:
        params["page"] = str(page)
    return _with_query(str(request.url_for("arena_class_detail", class_id=class_id)), params, fragment)


def classes_manage_list_url(request: Request, *, context: ClassNavContext, class_id: str | None = None) -> str:
    """Build the parent ``/classes/manage`` URL restored from ``back_*``."""
    return _with_query(
        str(request.url_for("arena_classes_manage")),
        context.parent_list_params(),
        f"class-{class_id}" if class_id else "",
    )


def problem_set_list_url(request: Request, *, class_id: str, context: ClassNavContext, fragment: str = "") -> str:
    """Build the URL of the problem-sets tab carrying the caller's context."""
    return class_manage_url(request, class_id=class_id, tab="problem-sets", context=context, fragment=fragment)


def problem_set_manage_url(request: Request, *, class_id: str, set_id: str, context: ClassNavContext) -> str:
    """Build a manage-problems URL carrying the caller's context."""
    return with_nav_context(
        str(request.url_for("arena_class_problem_set_manage", class_id=class_id, set_id=set_id)),
        context,
    )


def problem_set_report_url(request: Request, *, class_id: str, set_id: str, context: ClassNavContext) -> str:
    """Build a per-set report URL carrying the caller's context."""
    return with_nav_context(
        str(request.url_for("arena_class_problem_set_report", class_id=class_id, set_id=set_id)),
        context,
    )


async def require_problem_set_manager(
    request: Request,
    current_user: ArenaUser | None,
    *,
    class_id: str,
    session: AsyncSession,
) -> tuple[ArenaUser | RedirectResponse, Any | None]:
    """Return the logged-in teacher/admin and the class detail for a class page.

    Args:
        request: Current HTTP request.
        current_user: Authenticated Arena user, or ``None`` for guests.
        class_id: UUID of the ``arena_classes`` row being managed.
        session: Active database session.

    Returns:
        tuple: The user and the loaded class detail. When nobody is logged in,
        the first element is a login redirect and the second is ``None``; the
        caller must return that redirect before using the detail.

    Raises:
        HTTPException: 403 when the caller cannot manage classes or does not own
            this one, 404 when the class does not exist.
    """
    user_or_redirect = require_user(request, current_user)
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect, None
    if not is_manager(user_or_redirect):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        detail = await arena_class_detail_service.get_class_detail(session, class_id=class_id, today=date.today())
    except ArenaClassNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Class not found") from exc
    if user_or_redirect.role != ArenaRole.ARENA_ADMIN and detail.teacher_id != user_or_redirect.id:
        raise HTTPException(status_code=403, detail="Forbidden")
    return user_or_redirect, detail
