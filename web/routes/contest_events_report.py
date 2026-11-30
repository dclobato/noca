#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The "Contest events" report beside the contest stats (#391).

Staff-only: the page and its PDF list every unusual change to the contest, including
staff-only events, teams and staff reasons, so they admit the same roles as the stats
page (UberAdmin, contest admin, judge) and nobody else. Included by
:mod:`web.routes.contest_reports`, under its ``/c/{slug}/stats`` prefix.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse

from shared.contest_events import KIND_LABELS, ContestEventKind
from shared.enumerations import RoleEnum
from shared.pdf_errors import PdfUnavailableError
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_spool import RenderSpool
from shared.services.scoreboard_projection import ordinal_to_label
from web.config import settings
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.services.contest_event_service.report import build_contest_events_spec, build_event_rows
from web.services.export_rate_limit import web_admin_export_rate_limit, web_contest_report_rate_limit
from web.services.problem_service import get_contest_problems

logger = logging.getLogger(__name__)

router = APIRouter(tags=["contest_reports"])

_ALLOWED = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE)


def _parse_kinds(raw: list[str]) -> list[ContestEventKind]:
    """Keep the known kinds of a repeatable ``kind`` filter; unknown values are ignored."""
    known = {kind.value: kind for kind in ContestEventKind}
    return [known[value] for value in dict.fromkeys(raw) if value in known]


async def _filters(ctx: ContestContext, kind: list[str], problem: str | None) -> dict[str, Any]:
    """Validate the filters against the contest and describe them."""
    kinds = _parse_kinds(kind)
    problems = await get_contest_problems(ctx.session, ctx.contest)
    by_id = {item.id: item for item in problems}
    selected = by_id.get(problem) if problem else None
    parts = [", ".join(KIND_LABELS[item] for item in kinds) if kinds else "All events"]
    if selected is not None:
        parts.append(f"problem {ordinal_to_label(selected.ordinal)}")
    return {
        "kinds": kinds,
        "problem_id": selected.id if selected is not None else None,
        "problems": problems,
        "label": " · ".join(parts),
    }


def _pdf_url(request: Request, ctx: ContestContext, filters: dict[str, Any]) -> str:
    """Return the PDF link carrying the same filters (``kind`` repeated, as the page reads it)."""
    query = [("kind", kind.value) for kind in filters["kinds"]]
    if filters["problem_id"]:
        query.append(("problem", filters["problem_id"]))
    base = str(request.url_for("contest_events_report_pdf", slug=ctx.contest.login_slug))
    return f"{base}?{urlencode(query)}" if query else base


@router.get(
    "/events",
    response_class=HTMLResponse,
    name="contest_events_report",
    dependencies=[Depends(web_contest_report_rate_limit)],
)
async def contest_events_page(
    request: Request,
    ctx: Annotated[ContestContext, Depends(get_contest_context)],
    kind: Annotated[list[str], Query()] = [],  # noqa: B006 -- FastAPI copies query defaults
    problem: Annotated[str | None, Query()] = None,
) -> HTMLResponse:
    """Render the contest events, filterable by kind and problem.

    Args:
        request: Current HTTP request.
        ctx: Authorized contest context and database session.
        kind: Kinds to show (repeatable); all when empty.
        problem: Problem to restrict to.

    Returns:
        The report page.
    """
    ensure_allowed_role(ctx.actor, _ALLOWED)
    templates = request.app.state.templates
    context: dict[str, Any] = {
        "current_user": ctx.actor,
        "contest": ctx.contest,
        "access_blocked": ctx.contest.upcoming,
        "kind_choices": [(item.value, KIND_LABELS[item]) for item in ContestEventKind],
        "rows": [],
    }
    if not ctx.contest.upcoming:
        filters = await _filters(ctx, kind, problem)
        rows = await build_event_rows(
            ctx.session, ctx.contest, kinds=filters["kinds"], problem_id=filters["problem_id"]
        )
        context.update(
            rows=rows,
            problems=[(item.id, f"{ordinal_to_label(item.ordinal)} — {item.title}") for item in filters["problems"]],
            selected_kinds=[item.value for item in filters["kinds"]],
            selected_problem=filters["problem_id"],
            filter_label=filters["label"],
            pdf_configured=settings.SPOOL_DIR is not None,
            pdf_url=_pdf_url(request, ctx, filters),
        )
    response = templates.TemplateResponse(request, "admin/contest_events.html", context)
    response.headers["Cache-Control"] = "private, no-store"
    return cast(HTMLResponse, response)


@router.get(
    "/events/pdf",
    response_class=FileResponse,
    name="contest_events_report_pdf",
    dependencies=[Depends(web_contest_report_rate_limit), Depends(web_admin_export_rate_limit)],
)
async def contest_events_pdf(
    request: Request,
    ctx: Annotated[ContestContext, Depends(get_contest_context)],
    kind: Annotated[list[str], Query()] = [],  # noqa: B006 -- FastAPI copies query defaults
    problem: Annotated[str | None, Query()] = None,
) -> FileResponse:
    """Open the filtered contest events as an A4 landscape PDF.

    The role check runs before anything is read or rendered, so an unauthorized
    request never reaches the renderer or its cache.

    Args:
        request: Current HTTP request.
        ctx: Authorized contest context and database session.
        kind: Kinds to show (repeatable).
        problem: Problem to restrict to.

    Returns:
        An inline PDF from the renderer's content-addressed cache.
    """
    ensure_allowed_role(ctx.actor, _ALLOWED)
    if ctx.contest.upcoming:
        raise HTTPException(status_code=403, detail="Contest events are only available after the contest starts.")
    if settings.SPOOL_DIR is None:
        raise PdfUnavailableError(detail="PDF rendering is not configured.")
    filters = await _filters(ctx, kind, problem)
    rows = await build_event_rows(ctx.session, ctx.contest, kinds=filters["kinds"], problem_id=filters["problem_id"])
    spec = build_contest_events_spec(ctx.contest, rows, filter_label=filters["label"], brand_name=settings.BRAND_NAME)
    filename = f"{ctx.contest.login_slug}-contest-events.pdf"
    # Release the database connection before waiting on the isolated worker.
    await ctx.session.rollback()
    try:
        path = await ensure_render_pdf(
            request.app.state.valkey_runtime,
            RenderSpool(settings.SPOOL_DIR),
            spec,
            ttl_seconds=settings.RENDER_JOB_TTL_SECONDS,
            label="contest events PDF",
        )
    except RenderPdfError as exc:
        raise PdfUnavailableError(detail=str(exc), headers={"Retry-After": "5"}) from exc
    except OSError:
        logger.exception("Contest events PDF failed on the render spool")
        raise PdfUnavailableError(
            detail="The contest events PDF is temporarily unavailable.",
            headers={"Retry-After": "5"},
        ) from None
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=filename,
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )
