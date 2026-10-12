#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-request lookup of the mandatory notice a user still has to acknowledge.

A required notice must pop up on every page until the user acknowledges it, so
this cannot live in the login redirect chain (terms, 2FA, forced password
change), whose redirects fire once. It is instead an app-level dependency,
registered beside the authentication gate, that runs on **HTML page loads of
authenticated users** and leaves the answer in
``request.state.pending_required_announcement`` for ``_base.html`` to render.

The gate comes first and the session is opened only past it: JSON polls, SSE
streams, presence heartbeats, HTMX fragments, ``POST`` re-renders and the
``/auth`` pages neither run the queries nor borrow a connection for them. A
``POST`` that re-renders a page therefore shows no modal for that one render;
the next ``GET`` restores it.

Past the gate the queue is always asked for
(``arena.services.required_notice_service``): it joins the platform
announcements and the compulsory notices of the user's classes, and the second
half depends on the user's own recipient rows, so no process-wide answer can
stand in front of it. Looking the queue up records no view of anything.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError

from arena.services.required_notice_service import (
    NoticeOrigin,
    PendingRequiredNotice,
    next_pending_required_notice,
)

logger = logging.getLogger(__name__)

_STATE_ATTRIBUTE = "pending_required_announcement"


@dataclass(frozen=True, slots=True)
class RequiredNoticePrompt:
    """What the pop-up renders: the notice and where its two actions go.

    ``acknowledge_url`` is the form target of the source the notice comes
    from. ``view_url`` is called when the body is actually shown; it is
    ``None`` for a platform announcement, whose views are not tracked.
    """

    notice: PendingRequiredNotice
    acknowledge_url: str
    view_url: str | None


def _is_html_page_load(request: Request) -> bool:
    """Return whether the request is a browser navigation that renders ``_base.html``."""
    if request.method != "GET":
        return False
    if "text/html" not in request.headers.get("accept", ""):
        return False
    if request.headers.get("hx-request"):
        return False
    path = request.url.path
    return not (path == "/auth" or path.startswith("/auth/"))


def _prompt(request: Request, notice: PendingRequiredNotice) -> RequiredNoticePrompt:
    """Attach to a pending notice the endpoints of its own source."""
    if notice.origin == NoticeOrigin.CLASS:
        target = {"class_id": notice.class_id, "announcement_id": notice.id}
        return RequiredNoticePrompt(
            notice=notice,
            acknowledge_url=str(request.url_for("arena_class_board_acknowledge", **target)),
            view_url=str(request.url_for("arena_class_board_view", **target)),
        )
    return RequiredNoticePrompt(
        notice=notice,
        acknowledge_url=str(request.url_for("arena_announcement_acknowledge", announcement_id=notice.id)),
        view_url=None,
    )


async def load_pending_required_announcement(request: Request) -> None:
    """Store the first notice of the user's mandatory queue on ``request.state``.

    Reads only ``request.state.validated_token`` (populated by
    ``ArenaAuthMiddleware``) to learn the user id, so an anonymous request costs
    nothing. A database failure is logged and treated as "nothing pending": the
    pop-up is not worth failing the page, and the page's own queries will
    surface a real outage.

    Args:
        request: Incoming request.
    """
    setattr(request.state, _STATE_ATTRIBUTE, None)
    if not _is_html_page_load(request):
        return
    validation = getattr(request.state, "validated_token", None)
    user_id = getattr(validation, "sub", None) if validation is not None else None
    if not user_id:
        return
    session_factory = request.app.state.arena_db_session
    try:
        async with session_factory() as session:
            pending = await next_pending_required_notice(session, user_id=str(user_id))
    except SQLAlchemyError:
        logger.warning("Could not look up pending required notices for user %s", user_id, exc_info=True)
        return
    if pending is not None:
        setattr(request.state, _STATE_ATTRIBUTE, _prompt(request, pending))
