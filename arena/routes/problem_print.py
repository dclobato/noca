#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authenticated Arena problem printing through the PDF renderer."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_users import ArenaUser
from arena.routes.problem_view_helpers import recheck_arena_problem_access
from arena.services.problem_browse_service import get_enabled_problem_by_number
from arena.services.problem_print_service import ProblemPrintError, build_problem_print_spec, ensure_problem_pdf
from shared.http_params import DbId
from shared.pdf_errors import PdfUnavailableError
from shared.services.locked_testcase_reads import TestCaseNotPublic
from shared.services.render_spool import RenderSpool

logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["arena-problems"],
    dependencies=[Depends(arena_user_read_rate_limit), Depends(arena_problem_export_rate_limit)],
)


@router.get("/problems/{arena_number:dbid}/print", response_class=FileResponse, name="arena_problem_print")
async def arena_problem_print(
    request: Request,
    arena_number: DbId,
    current_user: Annotated[ArenaUser, Depends(require_arena_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> FileResponse:
    """Open an accessible problem's A4 PDF in the browser.

    Args:
        request: The current HTTP request.
        arena_number: The public Arena problem number.
        current_user: The authenticated viewer.
        session: Database session used to check access and snapshot content.

    Returns:
        An inline PDF rendered and cached by the renderer worker.
    """
    result = await get_enabled_problem_by_number(
        session,
        arena_number,
        viewer_id=current_user.id,
        viewer_role=current_user.role,
        viewer_can_edit=current_user.can_edit,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")
    problem, author = result
    try:
        spec = await build_problem_print_spec(
            session,
            problem,
            author,
            brand_name=settings.BRAND_NAME,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=recheck_arena_problem_access(session, problem, current_user),
        )
        # The job is now plain data. Release the read transaction before waiting
        # for a worker rather than holding a database connection in the queue.
        await session.rollback()
        path = await ensure_problem_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Problem not found") from exc
    except ProblemPrintError as exc:
        logger.warning("Arena problem %s PDF unavailable: %s", arena_number, exc)
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        # A missing or unwritable spool mount lands here; the viewer only sees a generic 503.
        logger.exception(
            "Arena problem %s PDF failed on the spool (NOCA_SPOOL_DIR=%s)", arena_number, settings.SPOOL_DIR
        )
        raise PdfUnavailableError(
            detail="The problem PDF is temporarily unavailable.", headers={"Retry-After": "5"}
        ) from None
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"arena-problem-{arena_number}.pdf",
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )
