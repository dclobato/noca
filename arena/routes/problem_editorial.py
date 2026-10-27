#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public Arena route for viewing a problem's editorial.

Routes:
  GET /problems/{arena_number}/editorial    arena_problem_editorial_view
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_users import ArenaUser
from arena.services import problem_browse_service
from arena.services.problem_print_service import ProblemPrintError, build_editorial_print_spec, ensure_problem_pdf
from shared.enumerations import ArenaEditorialReleasePolicy
from shared.http_params import DbId
from shared.pdf_errors import PdfUnavailableError
from shared.services.render_spool import RenderSpool
from shared.services.security_headers import allow_external_images

logger = logging.getLogger(__name__)

router = APIRouter(tags=["arena-problems"], dependencies=[Depends(arena_user_read_rate_limit)])


async def _editorial_response(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
    print_pdf: bool = False,
) -> Response:
    """Render a problem's editorial as a standalone Markdown page.

    The release-policy gate is re-checked here in full, independent of
    whether the problem detail page happened to show a link: a direct GET
    must not be able to bypass the gate.
    """
    result = await problem_browse_service.get_enabled_problem_by_number(
        session,
        arena_number,
        viewer_id=current_user.id,
        viewer_role=current_user.role,
        viewer_can_edit=current_user.can_edit,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author = result

    if not problem.editorial or problem.editorial_release_policy is ArenaEditorialReleasePolicy.NEVER:
        raise HTTPException(status_code=404, detail="This problem has no editorial.")

    if problem.editorial_release_policy is ArenaEditorialReleasePolicy.AFTER_AC:
        solved_at, _tried_at, _is_favorite = await problem_browse_service.get_user_problem_status(
            session, user_id=current_user.id, problem_id=problem.id
        )
        if solved_at is None:
            raise HTTPException(status_code=404, detail="This problem has no editorial.")

    if print_pdf:
        if settings.SPOOL_DIR is None:
            raise PdfUnavailableError(detail="PDF rendering is not configured.")
        spec = build_editorial_print_spec(problem, author, brand_name=settings.BRAND_NAME)
        await session.rollback()
        try:
            path = await ensure_problem_pdf(
                request.app.state.valkey_runtime,
                RenderSpool(settings.SPOOL_DIR),
                spec,
                ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
            )
        except (ProblemPrintError, OSError) as exc:
            logger.warning("Arena editorial %s PDF unavailable: %s", arena_number, exc)
            raise PdfUnavailableError(
                detail="The editorial PDF is temporarily unavailable.",
                headers={"Retry-After": "5"},
            ) from exc
        return FileResponse(
            path,
            media_type="application/pdf",
            filename=f"arena-editorial-{arena_number}.pdf",
            content_disposition_type="inline",
            headers={"Cache-Control": "private, no-store"},
        )

    return allow_external_images(
        HTMLResponse(
            request.app.state.arena_templates.get_template("problems/editorial_view.html").render(
                request=request,
                current_user=current_user,
                problem=problem,
                author=author,
                problem_label=str(problem.arena_number),
                editorial_content=problem.editorial,
            )
        )
    )


@router.get("/problems/{arena_number:dbid}/editorial", response_class=HTMLResponse, name="arena_problem_editorial_view")
async def arena_problem_editorial_view(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Display the editorial and its public problem metadata."""
    return await _editorial_response(request, arena_number, current_user, session)


@router.get(
    "/problems/{arena_number:dbid}/editorial/print",
    response_class=FileResponse,
    name="arena_problem_editorial_print",
    dependencies=[Depends(arena_problem_export_rate_limit)],
)
async def arena_problem_editorial_print(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Print an editorial after checking the same access and release policy as its page."""
    return await _editorial_response(request, arena_number, current_user, session, print_pdf=True)
