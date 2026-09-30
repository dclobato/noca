#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest admin routes for the problem booklet PDF (#269).

The booklet is rendered asynchronously by the renderer worker. ``POST`` asks
for it (materializing and enqueueing its parts), the status partial polls
until every part is cached, and the download merges the cached parts.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from shared.services.problem_package.upload import OwnedTemporaryFileResponse, temporary_package_path
from shared.services.render_queue import RenderQueueUnavailableError
from shared.services.render_spool import RenderSpool
from web.config import settings
from web.dependencies import ContestAdminContext, get_contest_admin_context
from web.routes.contest_admin_helpers import _html
from web.services.export_rate_limit import web_admin_export_rate_limit
from web.services.problem_booklet import (
    BookletAssemblyError,
    BookletPart,
    BookletStatus,
    PartState,
    booklet_parts,
    booklet_status,
    request_booklet,
    write_booklet,
)

router = APIRouter(prefix="/c/{slug}/admin", tags=["contest_admin"])


def _spool() -> RenderSpool | None:
    return RenderSpool(settings.SPOOL_DIR) if settings.SPOOL_DIR is not None else None


async def _parts(ctx: ContestAdminContext) -> list[BookletPart]:
    return await booklet_parts(
        ctx.session,
        ctx.contest,
        statement_dir=settings.PROBLEM_STATEMENT_DIR,
        testcase_dir=settings.PROBLEM_TESTCASE_DIR,
    )


def _status_partial(
    request: Request, ctx: ContestAdminContext, status: BookletStatus | None, *, error: str | None = None
) -> HTMLResponse:
    templates = request.app.state.templates
    return _html(
        templates.TemplateResponse(
            request,
            "admin/_booklet_status.html",
            {
                "contest": ctx.contest,
                "booklet": status,
                "booklet_error": error,
                "booklet_enabled": settings.SPOOL_DIR is not None,
                "PartState": PartState,
            },
        )
    )


@router.post(
    "/booklet",
    response_class=HTMLResponse,
    name="request_problem_booklet",
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def request_problem_booklet(
    request: Request,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> HTMLResponse:
    """Enqueue the booklet's parts and return the polling status partial."""
    spool = _spool()
    if spool is None:
        return _status_partial(request, ctx, None)
    parts = await _parts(ctx)
    try:
        status = await request_booklet(
            request.app.state.valkey_runtime, spool, parts, job_ttl_seconds=settings.RENDER_JOB_TTL_SECONDS
        )
    except RenderQueueUnavailableError:
        return _status_partial(request, ctx, None, error="The render queue is unavailable. Try again shortly.")
    return _status_partial(request, ctx, status)


@router.get("/booklet/status", response_class=HTMLResponse, name="problem_booklet_status")
async def problem_booklet_status(
    request: Request,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> HTMLResponse:
    """Return the booklet status partial (polled while parts are pending)."""
    spool = _spool()
    if spool is None:
        return _status_partial(request, ctx, None)
    parts = await _parts(ctx)
    return _status_partial(request, ctx, await booklet_status(request.app.state.valkey_runtime, spool, parts))


@router.get(
    "/booklet.pdf",
    name="download_problem_booklet",
    dependencies=[Depends(web_admin_export_rate_limit)],
)
async def download_problem_booklet(
    request: Request,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_contest_admin_context),
) -> Response:
    """Merge the rendered parts and download the booklet."""
    back = RedirectResponse(url=str(request.url_for("import_export", slug=ctx.contest.login_slug)), status_code=303)
    spool = _spool()
    if spool is None:
        flash("PDF rendering is not configured (NOCA_SPOOL_DIR).", FlashCategory.DANGER)
        return back
    parts = await _parts(ctx)
    status = await booklet_status(request.app.state.valkey_runtime, spool, parts)
    if status.state is not PartState.READY:
        flash("The problem booklet is not ready. Generate it first.", FlashCategory.WARNING)
        return back

    try:
        with temporary_package_path() as destination:
            await write_booklet(spool, parts, destination, title=ctx.contest.contest_name)
    except BookletAssemblyError as exc:
        flash(f"{exc}. Generate the booklet again.", FlashCategory.WARNING)
        return back
    return OwnedTemporaryFileResponse(
        destination,
        media_type="application/pdf",
        filename=f"{ctx.contest.login_slug}-problem-booklet.pdf",
    )
