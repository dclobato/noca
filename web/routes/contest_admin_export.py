#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from shared.pdf_errors import PdfUnavailableError
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_spool import RenderSpool
from web.config import settings
from web.dependencies import ContestAdminContext, get_contest_admin_context
from web.routes.contest_admin_helpers import _html
from web.services.contest_records_pdf_service import RecordsKind, build_contest_records_spec
from web.services.export_rate_limit import web_admin_export_rate_limit
from web.services.submissions_history_cache import get_submissions_history_data
from web.services.submissions_history_report import submissions_history_spec
from web.services.users_per_site_report_service import build_users_per_site_report

router = APIRouter(prefix="/c/{slug}/admin", tags=["contest_admin"])
logger = logging.getLogger(__name__)


@router.get("/export", name="export_page", response_class=HTMLResponse)
async def export_page(
    request: Request,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> HTMLResponse:
    templates = request.app.state.templates
    return _html(
        templates.TemplateResponse(
            request,
            "admin/export.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "pdf_configured": settings.SPOOL_DIR is not None,
            },
        )
    )


async def _records_pdf(
    request: Request, ctx: ContestAdminContext, kind: RecordsKind | Literal["submissions-history", "users-per-site"]
) -> FileResponse:
    """Snapshot authorized records, release the transaction, and await the renderer."""
    if kind != "users-per-site" and ctx.contest.upcoming:
        raise HTTPException(status_code=403, detail="Reports are only available after the contest starts.")
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")
    if kind == "users-per-site":
        login_url_obj = request.url_for("contest_login_get", slug=ctx.contest.login_slug)
        login_url = (
            settings.WEB_URL_BASE.rstrip("/") + str(login_url_obj.path) if settings.WEB_URL_BASE else str(login_url_obj)
        )
        spec = await build_users_per_site_report(ctx.session, ctx.contest, login_url)
    elif kind == "submissions-history":
        data = await get_submissions_history_data(ctx.session, ctx.contest, request.app.state.valkey_runtime)
        spec = submissions_history_spec(
            ctx.contest,
            data,
            base_url=settings.WEB_URL_BASE or str(request.base_url).rstrip("/"),
            brand_name=settings.BRAND_NAME,
        )
    else:
        spec = await build_contest_records_spec(
            ctx.session,
            ctx.contest,
            kind,
            brand_name=settings.BRAND_NAME,
            base_url=settings.WEB_URL_BASE or str(request.base_url).rstrip("/"),
        )
    filename = (
        f"noca-users-per-site-{ctx.contest.login_slug}.pdf"
        if kind == "users-per-site"
        else f"{ctx.contest.login_slug}-{kind}.pdf"
    )
    await ctx.session.rollback()
    try:
        path = await ensure_render_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
            label=f"{kind} PDF",
        )
    except RenderPdfError as exc:
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        logger.exception("Contest %s PDF failed on the render spool", kind)
        raise PdfUnavailableError(
            detail="The report PDF is temporarily unavailable.",
            headers={"Retry-After": "5"},
        ) from None
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=filename,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(
    "/export/clarifications.pdf",
    name="export_clarifications_pdf",
    response_class=FileResponse,
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def clarifications_pdf(
    request: Request, ctx: Annotated[ContestAdminContext, Depends(get_contest_admin_context)]
) -> FileResponse:
    """Open every contest clarification and announcement as an administrative PDF."""
    return await _records_pdf(request, ctx, "clarifications")


@router.get(
    "/export/submissions.pdf",
    name="export_submissions_pdf",
    response_class=FileResponse,
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def submissions_pdf(
    request: Request, ctx: Annotated[ContestAdminContext, Depends(get_contest_admin_context)]
) -> FileResponse:
    """Open all team submissions and their current judging decisions as a PDF."""
    return await _records_pdf(request, ctx, "submissions")


@router.get(
    "/export/submissions-history.pdf",
    name="export_submissions_history_pdf",
    response_class=FileResponse,
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def submissions_history_pdf(
    request: Request,
    ctx: Annotated[ContestAdminContext, Depends(get_contest_admin_context)],
) -> FileResponse:
    """Export every judgment and recorded dispatch, including recovered failures."""
    return await _records_pdf(request, ctx, "submissions-history")


@router.get("/export-events", name="export_contest_timeline", dependencies=[Depends(web_admin_export_rate_limit)])
async def export_contest_timeline(
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> Response:
    """Download a markdown contest timeline built from persisted contest history."""
    from web.services.contest_timeline_export_service import build_contest_timeline_report

    filename, content = await build_contest_timeline_report(ctx.session, ctx.contest)
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/users-per-site-report",
    name="users_per_site_report",
    response_class=FileResponse,
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def users_per_site_report(
    request: Request,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> FileResponse:
    """Open a PDF of contest rules and users grouped by site and role."""
    return await _records_pdf(request, ctx, "users-per-site")
