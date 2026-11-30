#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest stats route — analytics dashboard for admin/judge users."""

from __future__ import annotations

import logging
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse

from shared.enumerations import RoleEnum
from shared.pdf_errors import PdfUnavailableError
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_spool import RenderSpool
from web.config import settings
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.routes.contest_events_report import router as contest_events_router
from web.services.contest_report_cache import get_contest_report_page_data
from web.services.contest_report_pdf_service import build_contest_report_spec
from web.services.contest_report_service import ALL_VERDICTS
from web.services.contest_user_service import count_contest_teams, count_teams_by_site
from web.services.export_rate_limit import web_admin_export_rate_limit, web_contest_report_rate_limit
from web.services.site_service import get_site_in_contest, list_contest_sites

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/c/{slug}/stats", tags=["contest_reports"])
# The Contest events report (#391) lives beside the stats, under the same prefix.
router.include_router(contest_events_router)

_ALLOWED = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE)


def _html(response: object) -> HTMLResponse:
    return cast(HTMLResponse, response)


@router.get(
    "/",
    response_class=HTMLResponse,
    name="contest_reports",
    dependencies=[Depends(web_contest_report_rate_limit)],
)
async def view(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
    site: str | None = Query(default=None),
) -> HTMLResponse:
    """Render the contest stats page with aggregated analytics.

    `site` optionally scopes every figure on the page to one site's teams
    (an unrecognized or cross-contest id is silently treated as unscoped,
    the same forgiving handling a stale bookmark or hand-edited URL gets
    elsewhere on admin-only pages). Omitting it reports the whole contest.
    """
    templates = request.app.state.templates
    ensure_allowed_role(ctx.actor, _ALLOWED)
    contest = ctx.contest

    if contest.upcoming:
        return _html(
            templates.TemplateResponse(
                request,
                "admin/stats.html",
                {
                    "current_user": ctx.actor,
                    "contest": contest,
                    "access_blocked": True,
                    "report": None,
                    "chart_data": {},
                    "all_verdicts": ALL_VERDICTS,
                },
            )
        )

    context = await _report_context(request, ctx, site)
    return _html(templates.TemplateResponse(request, "admin/stats.html", context))


async def _report_context(request: Request, ctx: ContestContext, site: str | None) -> dict[str, Any]:
    """Load the report and validate its site scope for both output formats."""
    contest = ctx.contest
    sites = await list_contest_sites(ctx.session, contest.id)
    team_counts_by_site = await count_teams_by_site(ctx.session, contest)
    total_enrolled_teams = await count_contest_teams(ctx.session, contest)
    selected_site = await get_site_in_contest(ctx.session, contest, site)
    site_id = selected_site.id if selected_site else None
    enrolled_teams = team_counts_by_site.get(site_id, 0) if site_id else total_enrolled_teams

    page_data = await get_contest_report_page_data(
        ctx.session,
        contest,
        site_id=site_id,
        enrolled_teams=enrolled_teams,
        valkey=getattr(request.app.state, "valkey_runtime", None),
    )
    chart_data = {
        **page_data.chart_data,
        "duration_minutes": contest.duration_minutes,
        "elapsed_minutes": (contest.elapsed_time_seconds / 60) if contest.is_running else None,
    }

    site_tiles = [
        {
            "id": contest_site.id,
            "name": contest_site.sitename,
            "team_count": team_counts_by_site.get(contest_site.id, 0),
        }
        for contest_site in sites
    ]

    return {
        "current_user": ctx.actor,
        "contest": contest,
        "access_blocked": False,
        "report": page_data.report,
        "chart_data": chart_data,
        "all_verdicts": ALL_VERDICTS,
        "sites": site_tiles,
        "total_enrolled_teams": total_enrolled_teams,
        "selected_site_id": site_id,
        "selected_site_name": selected_site.sitename if selected_site else None,
    }


@router.get(
    "/pdf",
    response_class=FileResponse,
    name="contest_reports_pdf",
    dependencies=[Depends(web_contest_report_rate_limit), Depends(web_admin_export_rate_limit)],
)
async def pdf(
    request: Request,
    ctx: Annotated[ContestContext, Depends(get_contest_context)],
    site: Annotated[str | None, Query()] = None,
) -> FileResponse:
    """Open an authorized report as a light-theme A4 landscape PDF.

    Args:
        request: Current HTTP request.
        ctx: Authorized contest context and database session.
        site: Optional site scope, validated just like the stats page.

    Returns:
        An inline PDF from the renderer's content-addressed cache.
    """
    ensure_allowed_role(ctx.actor, _ALLOWED)
    if ctx.contest.upcoming:
        raise HTTPException(status_code=403, detail="Stats are only available after the contest starts.")
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")
    context = await _report_context(request, ctx, site)
    if context["report"]["total_submissions"] == 0:
        raise HTTPException(status_code=409, detail="No judged submissions yet for this report.")
    spec = build_contest_report_spec(ctx.contest, context, brand_name=settings.BRAND_NAME)
    filename = f"{ctx.contest.login_slug}-stats.pdf"
    # Release the database connection before waiting on the isolated worker.
    await ctx.session.rollback()
    try:
        path = await ensure_render_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
            label="report PDF",
        )
    except RenderPdfError as exc:
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        logger.exception("Contest report PDF failed on the render spool")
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
