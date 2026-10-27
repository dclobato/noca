#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena teacher routes for the evolution of one student's solution to a problem: the page and its PDF."""

from __future__ import annotations

import logging
from typing import Any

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
    html,
    read_nav_context,
    require_problem_set_manager,
    with_nav_context,
)
from arena.routes.submission_report_context import STUDENT_EVOLUTION_BACK_CONTEXT, evolution_attempt_anchor
from arena.services.arena_problem_set_service import (
    ArenaProblemSetNotFoundError,
    ArenaProblemSetPermissionError,
)
from arena.services.arena_submission_evolution_service import SubmissionEvolution, get_student_problem_evolution
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from arena.services.submission_evolution_print_service import (
    EvolutionPrintError,
    build_evolution_print_spec,
    ensure_evolution_pdf,
)
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema.arena import arena_users
from shared.enumerations import VERDICT_BADGE_CLASSES
from shared.pdf_errors import PdfUnavailableError
from shared.services.render_spool import RenderSpool

logger = logging.getLogger(__name__)

router = APIRouter(tags=["arena-classes"])

_EVOLUTION_PATH = "/classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/problems/{problem_id}/evolution"
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"


async def _load_evolution(
    request: Request,
    current_user: ArenaUser | None,
    session: AsyncSession,
    *,
    class_id: str,
    set_id: str,
    user_id: str,
    problem_id: str,
) -> RedirectResponse | tuple[ArenaUser, Any, str, SubmissionEvolution]:
    """Authorize the viewer and load the evolution both routes present.

    Args:
        request: Current HTTP request.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.
        class_id: UUID of the class; the problem set must belong to it.
        set_id: UUID of the problem set.
        user_id: UUID of the student.
        problem_id: UUID of the problem; must be part of the set.

    Returns:
        A login redirect for guests, else the viewer, the class detail, the
        student's name and the evolution.

    Raises:
        HTTPException: 403 when the caller does not manage the class; 404 when
            the class, set, student or problem does not exist or they do not
            belong together.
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
        evolution = await get_student_problem_evolution(
            session,
            actor_id=user_or_redirect.id,
            actor_role=user_or_redirect.role,
            class_id=class_id,
            set_id=set_id,
            user_id=user_id,
            problem_id=problem_id,
        )
    except ArenaProblemSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Problem set not found") from exc
    except ArenaProblemSetPermissionError as exc:
        raise HTTPException(status_code=403, detail="Forbidden") from exc
    return user_or_redirect, class_detail, student_name, evolution


@router.get(
    _EVOLUTION_PATH,
    response_class=HTMLResponse,
    name="arena_class_problem_set_report_student_evolution",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_report_student_evolution(
    request: Request,
    class_id: str,
    set_id: str,
    user_id: str,
    problem_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render every attempt of a student at one set problem, with diffs between attempts.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the problem set must belong to it.
        set_id: UUID of the problem set.
        user_id: UUID of the student.
        problem_id: UUID of the problem; must be part of the set.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        Response: The evolution page, or a login redirect for guests.

    Raises:
        HTTPException: 403 when the caller does not manage the class; 404 when
            the class, set, student or problem does not exist or they do not
            belong together.
    """
    loaded = await _load_evolution(
        request, current_user, session, class_id=class_id, set_id=set_id, user_id=user_id, problem_id=problem_id
    )
    if isinstance(loaded, RedirectResponse):
        return loaded
    viewer, class_detail, student_name, evolution = loaded

    nav_context = await read_nav_context(request)
    # Returning lands on a submission row of this problem, which opens its accordion.
    back_fragment = evolution.attempts[-1].submission_id if evolution.attempts else ""
    back_url = with_nav_context(
        str(
            request.url_for(
                "arena_class_problem_set_report_student",
                class_id=class_id,
                set_id=set_id,
                user_id=user_id,
            )
        ),
        nav_context,
        fragment=back_fragment,
    )
    templates = request.app.state.arena_templates
    return html(
        templates.TemplateResponse(
            request,
            "classes/problem_set_student_evolution.html",
            {
                "current_user": viewer,
                "class_detail": class_detail,
                "class_id": class_id,
                "set_id": set_id,
                "user_id": user_id,
                "student_name": student_name,
                "evolution": evolution,
                "back_url": back_url,
                "detail_back_params": {
                    "back_class_id": class_id,
                    "back_set_id": set_id,
                    "back_user_id": user_id,
                    "back_context": STUDENT_EVOLUTION_BACK_CONTEXT,
                    # The detail page hands these back, so its return link lands on the same lists.
                    **nav_context.params(),
                },
                "attempt_anchor": evolution_attempt_anchor,
                "max_diff_source_kib": MAX_DIFF_SOURCE_BYTES // 1024,
                "verdict_badge_classes": VERDICT_BADGE_CLASSES,
            },
        )
    )


@router.get(
    f"{_EVOLUTION_PATH}/print",
    response_class=FileResponse,
    name="arena_class_problem_set_report_student_evolution_print",
    dependencies=[Depends(arena_teacher_report_rate_limit)],
)
async def class_problem_set_report_student_evolution_print(
    request: Request,
    class_id: str,
    set_id: str,
    user_id: str,
    problem_id: str,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Open the evolution's A4 PDF in the browser.

    Args:
        request: Current HTTP request.
        class_id: UUID of the class; the problem set must belong to it.
        set_id: UUID of the problem set.
        user_id: UUID of the student.
        problem_id: UUID of the problem; must be part of the set.
        current_user: Authenticated Arena user, or ``None`` for guests.
        session: Active database session.

    Returns:
        Response: An inline PDF rendered and cached by the renderer worker, or
        a login redirect for guests.

    Raises:
        HTTPException: 403 and 404 as for the page; 503 when PDF rendering is
            not configured, fails, or does not finish in time.
    """
    loaded = await _load_evolution(
        request, current_user, session, class_id=class_id, set_id=set_id, user_id=user_id, problem_id=problem_id
    )
    if isinstance(loaded, RedirectResponse):
        return loaded
    viewer, class_detail, student_name, evolution = loaded
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")

    spec = build_evolution_print_spec(
        evolution,
        student_name=student_name,
        class_name=class_detail.name,
        brand_name=settings.BRAND_NAME,
        format_time=lambda moment: format_user_datetime(moment, viewer, _TIME_FORMAT),
    )
    # The job is now plain data. Release the read transaction before waiting
    # for a worker rather than holding a database connection in the queue.
    await session.rollback()
    try:
        path = await ensure_evolution_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
        )
    except EvolutionPrintError as exc:
        logger.warning("Arena solution evolution PDF unavailable: %s", exc)
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        # A missing or unwritable spool mount lands here; the viewer only sees a generic 503.
        logger.exception("Arena solution evolution PDF failed on the spool (NOCA_SPOOL_DIR=%s)", settings.SPOOL_DIR)
        raise PdfUnavailableError(
            detail="The solution evolution PDF is temporarily unavailable.",
            headers={"Retry-After": "5"},
        ) from None
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"arena-problem-{evolution.arena_number}-evolution.pdf",
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )
