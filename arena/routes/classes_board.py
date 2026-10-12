#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Class notice board: publication form, publication and the notice page.

The board itself has no page of its own: it is listed inside the **Notice
board** tab of the student class page and of the class management page (see
``class_board_listing``). What lives here is the
rest: the publication form, the publication, and the page of one notice, which
serves both views, returns to the tab the reader came from and records the
first view of a student. For whoever manages the class the same page carries
the tracking of the notice below its body. The view endpoint is in
``classes_board_tracking``; the acknowledgment of a compulsory notice is in
``classes_board_acknowledge``.

There is deliberately no route that edits, deletes or retracts a notice.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.class_board_access import load_readable_notice, manages_class
from arena.routes.class_board_listing import ORIGIN_MANAGE
from arena.routes.class_route_guards import (
    ClassNavContext,
    class_detail_url,
    class_manage_url,
    html,
    read_nav_context,
    require_problem_set_manager,
    require_user,
)
from arena.services import (
    arena_class_board_email_outbox_service,
    arena_class_board_service,
    arena_class_board_tracking_service,
    arena_class_board_view_service,
)
from arena.services.arena_class_board_email_outbox_service import ClassEmailIntervalError, ClassNoticeEmail
from arena.services.arena_class_board_query_service import BoardAccess
from arena.services.arena_class_service import (
    ArenaClassNotFoundError,
    ArenaClassPermissionError,
    ArenaClassValidationError,
)
from arena.services.pagination_service import parse_page
from arena.services.user_timezone_service import format_user_datetime

router = APIRouter(tags=["arena-classes"])


def _render_form(
    request: Request,
    *,
    user: ArenaUser,
    class_detail: Any,
    context: ClassNavContext,
    form: dict[str, Any],
    errors: list[str],
) -> HTMLResponse:
    """Render the publication form, re-filled with what the publisher typed."""
    templates = request.app.state.arena_templates
    class_id = class_detail.class_id
    return html(
        templates.TemplateResponse(
            request,
            "classes/board_form.html",
            {
                "current_user": user,
                "class_detail": class_detail,
                "form": form,
                "errors": errors,
                "permanence_statement": arena_class_board_service.PERMANENCE_STATEMENT,
                "title_max_length": arena_class_board_service.TITLE_MAX_LENGTH,
                "email_interval_hours": max(1, settings.CLASS_ANNOUNCEMENT_EMAIL_INTERVAL_SECONDS // 3600),
                "create_url": request.url_for("arena_class_board_publish", class_id=class_id),
                "back_url": class_manage_url(request, class_id=class_id, tab="board", context=context),
                "nav_params": context.back_params(),
            },
        )
    )


@router.get("/classes/{class_id}/board/new", response_class=HTMLResponse, name="arena_class_board_new")
async def class_board_new(
    request: Request,
    class_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the empty publication form for the class teacher or an admin."""
    user_or_redirect, class_detail = await require_problem_set_manager(
        request, current_user, class_id=class_id, session=session
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    return _render_form(
        request,
        user=user_or_redirect,
        class_detail=class_detail,
        context=await read_nav_context(request),
        form={"title": "", "body": "", "required": False, "send_email": False, "confirm_permanent": False},
        errors=[],
    )


@router.post("/classes/{class_id}/board", name="arena_class_board_publish")
async def class_board_publish(
    request: Request,
    class_id: str,
    flash: FlashDep,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Publish a permanent notice, or re-render the form with the refusal.

    A refusal answers ``200`` with the typed values rather than redirecting, so
    the Markdown draft is not lost. The title, the body, the compulsory option,
    the email option and the permanence confirmation are read from the form.
    With the email option the notice, its recipients and one outbox row per
    addressee are committed together; the dispatcher is woken only after that
    commit. A teacher who published with email in this class less than the
    configured interval ago is refused, with the time of the next permitted
    publication, and nothing is written.

    Raises:
        HTTPException: 403 when the caller may not publish to this class, 404
            when the class does not exist.
    """
    user_or_redirect, class_detail = await require_problem_set_manager(
        request, current_user, class_id=class_id, session=session
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    user = user_or_redirect
    submitted = await request.form()
    title = str(submitted.get("title") or "")
    body = str(submitted.get("body") or "")
    confirmed = submitted.get("confirm_permanent") is not None
    required = submitted.get("required") is not None
    send_email = submitted.get("send_email") is not None
    context = await read_nav_context(request)
    if class_detail is None:
        raise HTTPException(status_code=404, detail="Class not found")
    email = (
        ClassNoticeEmail(
            interval_seconds=settings.CLASS_ANNOUNCEMENT_EMAIL_INTERVAL_SECONDS,
            class_name=class_detail.name,
            notice_url_for=lambda announcement_id: str(
                request.url_for("arena_class_board_detail", class_id=class_id, announcement_id=announcement_id)
            ),
            job_ttl_seconds=settings.EMAIL_QUEUE_JOB_TTL_SECONDS,
        )
        if send_email
        else None
    )
    try:
        published = await arena_class_board_service.publish_class_announcement(
            session,
            actor_id=user.id,
            actor_role=user.role,
            actor_label=user.nome,
            class_id=class_id,
            title=title,
            body=body,
            permanence_confirmed=confirmed,
            required=required,
            email=email,
        )
        await session.commit()
    except ClassEmailIntervalError as exc:
        when = format_user_datetime(exc.next_allowed_at, user)
        message = f"You already published a notice with email in this class. Publish with email again after {when}."
        return _render_form(
            request,
            user=user,
            class_detail=class_detail,
            context=context,
            form={
                "title": title,
                "body": body,
                "required": required,
                "send_email": send_email,
                "confirm_permanent": confirmed,
            },
            errors=[message],
        )
    except ArenaClassValidationError as exc:
        # Nothing was written: validation runs before the first insert. The
        # session is left alone so the user loaded on it can still be rendered;
        # closing it at the end of the request releases the class lock.
        return _render_form(
            request,
            user=user,
            class_detail=class_detail,
            context=context,
            form={
                "title": title,
                "body": body,
                "required": required,
                "send_email": send_email,
                "confirm_permanent": confirmed,
            },
            errors=[str(exc)],
        )
    except ArenaClassNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Class not found") from exc
    except ArenaClassPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    if email is not None:
        wakeup = getattr(request.app.state, "class_notice_email_wakeup", None)
        if wakeup is not None:
            wakeup.set()
    flash(f"Notice “{published.announcement.title}” published.", FlashCategory.SUCCESS)
    # A new notice is the first row of the first page, whatever page the form was opened from.
    first_page = ClassNavContext(
        back_page=context.back_page,
        back_search=context.back_search,
        back_sort=context.back_sort,
        back_direction=context.back_direction,
    )
    return RedirectResponse(
        url=class_manage_url(
            request,
            class_id=class_id,
            tab="board",
            context=first_page,
            fragment=f"notice-{published.announcement.id}",
        ),
        status_code=303,
    )


@router.get(
    "/classes/{class_id}/board/{announcement_id}",
    response_class=HTMLResponse,
    name="arena_class_board_detail",
)
async def class_board_detail(
    request: Request,
    class_id: str,
    announcement_id: str,
    origin: str | None = None,
    page: str | None = None,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render one notice of a class board and record the reader's first view.

    The same page serves the student view and the management view. ``origin``
    only chooses where the back button leads, and ``origin=manage`` is honoured
    only for whoever manages the class. Whoever manages the class -- the class
    teacher and admins, whatever the origin -- also gets the tracking of the
    notice below its body: totals and all recipients, grouped by completion
    and ordered by name within each group. Nobody else has it queried or
    rendered. A former member reading a compulsory notice still unacknowledged gets no way back to
    the board.

    Showing the body is what counts as viewing it, so this ``GET`` writes: the
    first authorized ``GET`` by a student the notice is addressed to stamps the
    first view, committed before the page is rendered, and later ones keep it.
    An admin and the class teacher are never recorded. ``HEAD`` is not served
    (405) and would not be recorded. Prefetch requests are not told apart from
    ordinary ones; Arena pages ask for none.

    Args:
        request: Current HTTP request.
        class_id: UUID of the ``arena_classes`` row.
        announcement_id: UUID of the notice; it must belong to that class.
        origin: ``manage`` when opened from the management page.
        page: Page of the list the reader came from.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        Response: The rendered notice, or a login redirect for guests.

    Raises:
        HTTPException: 404 when the class or the notice does not exist, the
            notice belongs to another class, or the caller may not read it. The
            answer is the same in every case, so it never confirms that a
            notice exists.
    """
    user_or_redirect = require_user(request, current_user)
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    user = user_or_redirect
    notice = await load_readable_notice(session, class_id=class_id, announcement_id=announcement_id, user=user)
    class_detail, announcement, access = notice.class_detail, notice.announcement, notice.access
    # Only a GET shows the body. The guard is explicit so that a HEAD reaching
    # this handler could never count as a view.
    if request.method == "GET" and await arena_class_board_view_service.record_first_view(
        session,
        announcement=announcement,
        teacher_id=class_detail.teacher_id,
        user_id=user.id,
        user_role=user.role,
        access=access,
    ):
        await session.commit()

    list_page = parse_page(page)
    fragment = f"notice-{announcement.id}"
    back_url: str | None = None
    manager = manages_class(user, class_detail.teacher_id)
    if origin == ORIGIN_MANAGE and manager:
        context = replace(await read_nav_context(request), page=str(list_page))
        back_url = class_manage_url(request, class_id=class_id, tab="board", context=context, fragment=fragment)
    elif access == BoardAccess.GENERAL:
        back_url = class_detail_url(request, class_id=class_id, tab="board", page=list_page, fragment=fragment)

    tracking: dict[str, Any] | None = None
    if manager:
        tracking = {
            "totals": await arena_class_board_tracking_service.get_tracking_totals(
                session, announcement_id=announcement.id, class_id=class_id
            ),
            "recipients": await arena_class_board_tracking_service.list_recipients(
                session,
                announcement_id=announcement.id,
                class_id=class_id,
            ),
        }

    email_status: list[dict[str, object]] | None = None
    if manager and announcement.email_requested:
        email_status = arena_class_board_email_outbox_service.summarize_email_status(
            await arena_class_board_email_outbox_service.count_by_state(session, announcement.id)
        )

    templates = request.app.state.arena_templates
    return html(
        templates.TemplateResponse(
            request,
            "classes/board_detail.html",
            {
                "current_user": user,
                "class_detail": class_detail,
                "announcement": announcement,
                "back_url": back_url,
                "tracking": tracking,
                "email_status": email_status,
            },
        )
    )
