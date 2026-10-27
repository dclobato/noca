#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena teacher problem-set report routes: the page and its PDF."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user
from arena.dependencies.export_rate_limit import arena_teacher_report_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.class_route_guards import (
    ClassNavContext,
    html,
    problem_set_list_url,
    problem_set_report_url,
    read_nav_context,
    require_problem_set_manager,
)
from arena.services import arena_problem_set_management_service
from arena.services.arena_problem_set_feedback_service import (
    get_problem_set_student_feedback,
    student_has_problem_set_submission,
)
from arena.services.arena_problem_set_report_service import (
    StudentProblemGroup,
    get_student_problem_submissions_for_set,
)
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
)
from arena.services.problem_set_report_print_service import (
    ProblemSetReportPrintError,
    build_report_print_spec,
    ensure_report_pdf,
)
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema.arena import arena_users
from shared.enumerations import VERDICT_BADGE_CLASSES
from shared.pdf_errors import PdfUnavailableError
from shared.services.render_spool import RenderSpool

logger = logging.getLogger(__name__)

router = APIRouter(tags=["arena-classes"])


@router.get(
    "/classes/{class_id}/problem-sets/{set_id}/report",
    response_class=HTMLResponse,
    name="arena_class_problem_set_report",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_report(
    request: Request,
    class_id: str,
    set_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the teacher problem-set report page."""
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    try:
        report_data = await arena_problem_set_management_service.build_teacher_problem_set_report(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            now=datetime.now(UTC),
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    templates = request.app.state.arena_templates
    nav_context = await read_nav_context(request)
    deadline = report_data.deadline
    if deadline is not None and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    similarity_url = None
    if deadline is not None and deadline <= datetime.now(UTC):
        # Open lists get no entry; the report route itself still authorizes direct access.
        similarity_url = str(
            request.url_for(
                "arena_class_problem_set_similarity", class_id=class_id, set_id=set_id
            ).include_query_params(**nav_context.params("problem-sets"))
        )
    return html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_report.html",
            {
                "current_user": user_or_redirect,
                "class_detail": class_detail,
                "class_id": class_id,
                "report": report_data,
                "back_url": problem_set_list_url(
                    request,
                    class_id=class_id,
                    context=nav_context,
                    fragment=f"set-{set_id}",
                ),
                "nav_params": nav_context.params(),
                "similarity_url": similarity_url,
                "verdict_badge_classes": VERDICT_BADGE_CLASSES,
            },
        )
    )


@router.get(
    "/classes/{class_id}/problem-sets/{set_id}/report/print",
    response_class=FileResponse,
    name="arena_class_problem_set_report_print",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_report_print(
    request: Request,
    class_id: str,
    set_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Open the report's A4 PDF in the browser.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the problem set must belong to it.
        set_id: UUID of the problem set.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        Response: An inline PDF rendered and cached by the renderer worker, or
        a login redirect for guests.

    Raises:
        HTTPException: 403 and 404 as for the page; 503 when PDF rendering is
            not configured, fails, or does not finish in time.
    """
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect
    if class_detail is None:
        raise HTTPException(status_code=404, detail="Class not found")
    viewer = user_or_redirect
    try:
        report_data = await arena_problem_set_management_service.build_teacher_problem_set_report(
            session,
            actor_id=viewer.id,
            actor_role=viewer.role,
            set_id=set_id,
            now=datetime.now(UTC),
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")

    spec = build_report_print_spec(
        report_data,
        class_name=class_detail.name,
        brand_name=settings.BRAND_NAME,
        format_time=lambda moment: format_user_datetime(moment, viewer),
    )
    # The job is now plain data. Release the read transaction before waiting
    # for a worker rather than holding a database connection in the queue.
    await session.rollback()
    try:
        path = await ensure_report_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
        )
    except ProblemSetReportPrintError as exc:
        logger.warning("Arena problem set report PDF unavailable: %s", exc)
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        # A missing or unwritable spool mount lands here; the viewer only sees a generic 503.
        logger.exception("Arena problem set report PDF failed on the spool (NOCA_SPOOL_DIR=%s)", settings.SPOOL_DIR)
        raise PdfUnavailableError(
            detail="The problem set report PDF is temporarily unavailable.",
            headers={"Retry-After": "5"},
        ) from None
    return FileResponse(
        path,
        media_type="application/pdf",
        filename="arena-problem-set-report.pdf",
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )


async def render_student_problem_set_report(
    request: Request,
    class_id: str,
    set_id: str,
    user_id: str,
    nav_context: ClassNavContext,
    current_user: ArenaUser | None,
    session: AsyncSession,
    feedback_draft: str | None = None,
    feedback_error: str | None = None,
) -> Response:
    """Render the teacher's submission drill-down and overall-feedback editor.

    A validation refusal receives this renderer with the submitted Markdown,
    avoiding a redirect that would discard a teacher's draft.
    """
    user_or_redirect, class_detail = await require_problem_set_manager(
        request,
        current_user,
        class_id=class_id,
        session=session,
    )
    if isinstance(user_or_redirect, RedirectResponse):
        return user_or_redirect

    student_name = await session.scalar(select(arena_users.c.nome).where(arena_users.c.id == user_id))
    if student_name is None:
        raise HTTPException(status_code=404, detail="Student not found")

    try:
        groups: tuple[StudentProblemGroup, ...] = await get_student_problem_submissions_for_set(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            set_id=set_id,
            user_id=user_id,
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc

    feedback = await get_problem_set_student_feedback(
        session,
        problem_set_id=set_id,
        student_id=user_id,
    )
    can_leave_feedback = await student_has_problem_set_submission(
        session,
        problem_set_id=set_id,
        student_id=user_id,
    )

    templates = request.app.state.arena_templates
    return html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_student_submissions.html",
            {
                "current_user": user_or_redirect,
                "class_detail": class_detail,
                "class_id": class_id,
                "set_id": set_id,
                "user_id": user_id,
                "student_name": student_name,
                "groups": groups,
                "feedback": feedback,
                "can_leave_feedback": can_leave_feedback,
                "feedback_draft": feedback_draft,
                "feedback_error": feedback_error,
                "nav_params": nav_context.params(),
                "back_url": problem_set_report_url(request, class_id=class_id, set_id=set_id, context=nav_context),
                "verdict_badge_classes": VERDICT_BADGE_CLASSES,
            },
        )
    )


@router.get(
    "/classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}",
    response_class=HTMLResponse,
    name="arena_class_problem_set_report_student",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_report_student(
    request: Request,
    class_id: str,
    set_id: str,
    user_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render all submissions by one student for the problems in a problem set."""
    return await render_student_problem_set_report(
        request,
        class_id=class_id,
        set_id=set_id,
        user_id=user_id,
        nav_context=await read_nav_context(request),
        current_user=current_user,
        session=session,
    )
