#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem browsing routes for the Arena platform.

The global and collection-scoped catalogue lists are public; they keep the optional
``current_user`` dependency, following the same pattern used in
``arena/routes/root.py`` and ``arena/routes/help.py``.  Every other route here
(problem detail and its sub-resources, submit, favorite, request-removal)
requires a logged-in user via ``require_arena_user``.

Routes:
  GET  /problems                                        arena_problem_list
  GET  /problems/{arena_number}                         arena_problem_detail
  GET  /problems/{arena_number}/rating-history          arena_problem_rating_history_public
  GET  /problems/{arena_number}/statistics              arena_problem_statistics
  GET  /problems/{arena_number}/statistics.json         arena_problem_statistics_data
  GET  /problems/{arena_number}/sample-testcases.zip    arena_problem_sample_testcases_zip
  GET  /problems/{arena_number}/export                  arena_problem_export
  POST /problems/{arena_number}/submit                  arena_problem_submit
  POST /problems/{arena_number}/favorite                arena_problem_toggle_favorite
  POST /problems/{arena_number}/request-removal         arena_problem_request_removal
"""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.problem_catalogue import router as catalogue_router
from arena.routes.problem_detail import router as detail_router
from arena.routes.problem_downloads import router as download_router
from arena.routes.problem_view_helpers import _accessible_problem, _html
from arena.services import (
    admin_problem_io_service as admin_problem_io_service,
)
from arena.services import (
    arena_favorite_service,
    problem_browse_service,
    problem_stats_service,
)
from arena.services import (
    problem_tc_export_service as problem_tc_export_service,
)
from arena.services.problem_catalogue_query import safe_sort
from arena.services.submission_service import (
    ArenaSubmissionRateLimitError,
    ArenaSubmissionServiceError,
    create_arena_submission,
)
from arena.services.user_timezone_service import format_user_datetime
from shared.enumerations import (
    ArenaNotificationKind,
    ArenaRole,
)
from shared.http_params import DbId
from shared.services.arena_notification_service import create_arena_notification
from shared.services.valkey_service.queue_ops import enqueue_arena_submission_job

logger = logging.getLogger(__name__)

# Preserve the existing import used by catalogue-search callers and tests.
_safe_sort = safe_sort

#: Answered when production has no export cache configured. Arena refuses to
#: start in that state, so this is the guard for a configuration that changed
#: under a running process rather than the expected path.
UNCACHED_IN_PRODUCTION_DETAIL = "Problem export cache is not configured."


router = APIRouter(tags=["arena-problems"], dependencies=[Depends(arena_user_read_rate_limit)])
router.include_router(catalogue_router)
router.include_router(detail_router)
router.include_router(download_router)


@router.get(
    "/problems/{arena_number:dbid}/rating-history",
    name="arena_problem_rating_history_public",
)
async def arena_problem_rating_history_public(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the rating history for a problem.

    Requires a logged-in user.  Only enabled problems are reachable.

    Args:
        arena_number: Public arena number of the problem.
        session: Async database session.

    Returns:
        JSONResponse: ``{"history": [{"ts": "<ISO8601>", "rating": <float>}, ...]}``
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    history = await problem_browse_service.get_problem_rating_history(session, problem.id)
    for row in history:
        row["ts_display"] = format_user_datetime(
            datetime.fromisoformat(str(row["ts"])),
            current_user,
            "%Y-%m-%d",
        )
    return JSONResponse({"history": history})


@router.get(
    "/problems/{arena_number:dbid}/statistics",
    response_class=HTMLResponse,
    name="arena_problem_statistics",
)
async def arena_problem_statistics(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the per-problem statistics page.

    The charts and tables are populated client-side from the precomputed
    statistics JSON endpoint and the existing rating-history endpoint.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        HTMLResponse: The rendered statistics page.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    rating_history_url = str(request.url_for("arena_problem_rating_history_public", arena_number=arena_number))
    stats_data_url = str(request.url_for("arena_problem_statistics_data", arena_number=arena_number))
    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_statistics.html",
            {
                "current_user": current_user,
                "problem": problem,
                "rating_history_url": rating_history_url,
                "stats_data_url": stats_data_url,
                "detail_url": detail_url,
            },
        )
    )


@router.get(
    "/problems/{arena_number:dbid}/statistics.json",
    name="arena_problem_statistics_data",
)
async def arena_problem_statistics_data(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the precomputed statistics payload for a problem.

    Requires a logged-in user.  Only enabled problems are reachable.  Returns
    ``{}`` when statistics have not been computed yet so the client can render
    an empty state.  Timestamps gain a ``*_display`` twin in the viewer's
    timezone, and each first/last solver gains a ``profile_url`` when the
    viewer may open that profile.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        JSONResponse: The decorated statistics payload, or ``{}``.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    stats = await problem_stats_service.get_problem_statistics_for_viewer(
        session,
        problem.id,
        current_user,
        lambda user_id: str(request.url_for("arena_user_profile_public", user_id=user_id)),
    )
    return JSONResponse(stats)


@router.post("/problems/{arena_number:dbid}/submit", name="arena_problem_submit")
async def arena_problem_submit(
    request: Request,
    arena_number: DbId,
    flash: FlashDep,
    language_id: str = Form(default=""),
    source_code: str = Form(default=""),
    problem_set_id: str = Form(default=""),
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Accept a code submission for an Arena problem.

    Creates an ``arena_submissions`` row and an ``arena_submission_judgments``
    row in QUEUED state, commits the transaction, then enqueues the job for the
    autojudge worker.  Redirects to the user's submissions tab on success.

    ``language_id`` and ``source_code`` default to empty string so browsers can
    submit an empty textarea without a 422 — the service validates both fields
    and raises ``ArenaSubmissionServiceError`` which is caught and flashed back.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        flash: Flash message dependency.
        language_id: Selected language ID (from the submission form).
        source_code: Raw source code submitted by the user.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        Response: 303 redirect to submissions tab on success, or back to the
            problem detail page with a flash error on failure.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))
    bypass = current_user.role in {ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_JUDGE}
    try:
        creation = await create_arena_submission(
            session=session,
            user_id=current_user.id,
            problem_id=problem.id,
            language_id=language_id,
            source_code=source_code,
            problem_set_id=problem_set_id or None,
            bypass_rate_limit=bypass,
            rate_limit_window_minutes=settings.ARENA_RATE_LIMIT_WINDOW_MINUTES,
            rate_limit_max_submissions=settings.ARENA_RATE_LIMIT_MAX_SUBMISSIONS,
        )
    except ArenaSubmissionRateLimitError as exc:
        next_time = format_user_datetime(exc.next_allowed_at, current_user, "%H:%M:%S %Z")
        flash(f"Submission limit reached. You can submit again after {next_time}.", FlashCategory.DANGER)
        return RedirectResponse(url=detail_url, status_code=303)
    except ArenaSubmissionServiceError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return RedirectResponse(url=detail_url, status_code=303)

    await session.commit()
    await enqueue_arena_submission_job(request.app.state.valkey_runtime, creation.job)

    if creation.rate_limit_exceeded:
        message = (
            f"Rate limit exceeded "
            f"({settings.ARENA_RATE_LIMIT_MAX_SUBMISSIONS} per "
            f"{settings.ARENA_RATE_LIMIT_WINDOW_MINUTES} min) — allowed as staff."
        )
        if creation.rate_limit_next_allowed_at is not None:
            next_time = format_user_datetime(creation.rate_limit_next_allowed_at, current_user, "%H:%M:%S %Z")
            message += f" A regular user could submit again after {next_time}."
        flash(message, FlashCategory.WARNING)

    profile_url = str(request.url_for("arena_user_profile")) + "?tab=submissions"
    return RedirectResponse(url=profile_url, status_code=303)


@router.post("/problems/{arena_number:dbid}/favorite", name="arena_problem_toggle_favorite")
async def arena_problem_toggle_favorite(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Toggle the favorite status of a problem for the current user.

    Returns JSON ``{"is_favorite": true/false}``.  Unknown or disabled problems
    receive a 404.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        JSONResponse: ``{"is_favorite": <bool>}`` on success.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    now_favorite = await arena_favorite_service.toggle_favorite(
        session,
        user_id=current_user.id,
        problem_id=problem.id,
    )
    await session.commit()
    return JSONResponse({"is_favorite": now_favorite})


@router.post("/problems/{arena_number:dbid}/request-removal", name="arena_problem_request_removal")
async def arena_problem_request_removal(
    request: Request,
    arena_number: DbId,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Handle a problem removal request submitted by the problem's owner.

    Only the problem owner without edit rights may trigger this flow. Sends a
    durable notification to every ARENA_ADMIN user linking them to the admin
    edit page.  Uses ``source_ref`` idempotency so repeated requests do not
    create duplicate notifications.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        flash: Flash message dependency.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        Response: 303 redirect to the problem detail page.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))

    if current_user.id != problem.owner_id:
        raise HTTPException(status_code=403, detail="Not the problem owner")
    if current_user.role == ArenaRole.ARENA_ADMIN or current_user.can_edit:
        raise HTTPException(status_code=403, detail="Use the edit page to manage this problem")

    admin_rows = await session.execute(select(ArenaUser).where(ArenaUser.role == ArenaRole.ARENA_ADMIN))
    admins = admin_rows.scalars().all()

    source_ref = f"problem-removal-request:{problem.id}:{current_user.id}"
    for admin in admins:
        await create_arena_notification(
            session,
            user_id=admin.id,
            notification_kind=ArenaNotificationKind.PROBLEM_REMOVAL_REQUEST,
            title="Problem removal requested",
            message=(f'{current_user.nome} requested removal of problem "#{problem.arena_number} — {problem.title}".'),
            source_ref=source_ref,
            context={"problem_id": problem.id},
        )

    await session.commit()
    flash("Your removal request has been sent to the administrators.", FlashCategory.SUCCESS)
    return RedirectResponse(url=detail_url, status_code=303)
