#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Judge diagnostics history on the Arena submission detail page (#340, #347).

Shown for interactive and standard problems alike; interactive-only measures
read "Not applicable" on standard judgments.

Only Arena administrators see the dispatch history. Owners and authorized
teachers keep the existing attempt and transcript view on the detail page, but
neither the summary nor these fragment routes. Both routes require the admin
role themselves, so hiding the section is never the only guard.

Routes:
  GET /submissions/{submission_id}/diagnostics/summary                          arena_submission_diagnostics_summary
  GET /submissions/{submission_id}/diagnostics/dispatches/{dispatch_id}/cases   arena_submission_diagnostics_cases
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_users import ArenaUser
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema import arena_submission_judgments, arena_submissions
from shared.enumerations import ArenaRole, Verdict
from shared.http_params import PageNumber
from shared.services.arena_query_helpers import single_active_arena_judgment_subquery
from shared.services.judge_diagnostics_model import JudgmentDiagnostics
from shared.services.judge_diagnostics_view import (
    build_judgment_diagnostics,
    dispatch_belongs_to_judgment,
    load_dispatch_cases,
)

router = APIRouter(tags=["arena-submissions"], dependencies=[Depends(arena_user_read_rate_limit)])

_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"


def _formatter(user: ArenaUser) -> Any:
    """Return a timestamp formatter in the viewer's time zone, with the zone named."""

    def format_datetime(value: datetime) -> str:
        return format_user_datetime(value, user, _DATETIME_FORMAT)

    return format_datetime


async def _active_judgment(session: AsyncSession, submission_id: str) -> tuple[str, str | None] | None:
    """Return ``(judgment_id, final_verdict)`` of a submission's active judgment.

    The active judgment is the newest non-superseded one, including an internal
    failure, the same row the detail page shows.

    Returns:
        The pair, or ``None`` when the submission is unknown or unjudged.
    """
    active = single_active_arena_judgment_subquery(
        select(arena_submissions.c.id).where(arena_submissions.c.id == submission_id)
    )
    row = (
        await session.execute(
            select(arena_submission_judgments.c.id, arena_submission_judgments.c.final_verdict).select_from(
                arena_submission_judgments.join(active, arena_submission_judgments.c.id == active.c.id)
            )
        )
    ).one_or_none()
    if row is None:
        return None
    verdict = row.final_verdict
    return str(row.id), (str(getattr(verdict, "value", verdict)) if verdict is not None else None)


def _context(
    request: Request, user: ArenaUser, submission_id: str, diagnostics: JudgmentDiagnostics, verdict: str | None
) -> dict[str, Any]:
    """Return the variables the summary partial expects."""
    return {
        "diagnostics": diagnostics,
        "diagnostics_format_dt": _formatter(user),
        "diagnostics_summary_url": str(
            request.url_for("arena_submission_diagnostics_summary", submission_id=submission_id)
        ),
        "diagnostics_case_urls": {
            dispatch.id: str(
                request.url_for(
                    "arena_submission_diagnostics_cases", submission_id=submission_id, dispatch_id=dispatch.id
                )
            )
            for dispatch in diagnostics.dispatches
        },
        # The detail page renders the retained attempts unless the verdict is AC.
        "diagnostics_transcript_shown": verdict != Verdict.AC.value,
    }


async def build_detail_diagnostics_context(
    request: Request, session: AsyncSession, user: ArenaUser, submission_id: str
) -> dict[str, Any]:
    """Build the detail page's diagnostics section for an Arena administrator.

    Args:
        request: Current request, for URL building.
        session: Open database session.
        user: The viewer of the detail page.
        submission_id: Submission shown on the page.

    Returns:
        The context keys, or an empty mapping for non-admins and unjudged
        submissions.
    """
    if user.role != ArenaRole.ARENA_ADMIN.value:
        return {}
    active = await _active_judgment(session, submission_id)
    if active is None:
        return {}
    judgment_id, verdict = active
    diagnostics = await build_judgment_diagnostics(session, domain="arena", judgment_id=judgment_id)
    if diagnostics is None:
        return {}
    return _context(request, user, submission_id, diagnostics, verdict)


def _html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


@router.get(
    "/submissions/{submission_id}/diagnostics/summary",
    response_class=HTMLResponse,
    name="arena_submission_diagnostics_summary",
)
async def arena_submission_diagnostics_summary(
    request: Request,
    submission_id: str,
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the diagnostics summary fragment (the section's "Refresh").

    Args:
        request: Current request.
        submission_id: Submission whose active judgment is summarized.
        current_user: The Arena administrator (401/403 otherwise).
        session: Open database session.

    Returns:
        The summary fragment.

    Raises:
        HTTPException: 404 for an unknown or unjudged submission.
    """
    active = await _active_judgment(session, submission_id)
    if active is None:
        raise HTTPException(status_code=404)
    judgment_id, verdict = active
    diagnostics = await build_judgment_diagnostics(session, domain="arena", judgment_id=judgment_id)
    if diagnostics is None:
        raise HTTPException(status_code=404)
    return _html(
        request.app.state.arena_templates.TemplateResponse(
            request,
            "_partials/judge_diagnostics_summary.html",
            # Refresh replaces only the summary; the conversation on the page is the
            # one loaded with the page, so the summary must not claim it is current.
            _context(request, current_user, submission_id, diagnostics, verdict) | {"diagnostics_refreshed": True},
        )
    )


@router.get(
    "/submissions/{submission_id}/diagnostics/dispatches/{dispatch_id}/cases",
    response_class=HTMLResponse,
    name="arena_submission_diagnostics_cases",
)
async def arena_submission_diagnostics_cases(
    request: Request,
    submission_id: str,
    dispatch_id: str,
    page: PageNumber = 1,
    current_user: ArenaUser = Depends(require_arena_admin),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render one page of a dispatch's case attempts.

    Args:
        request: Current request.
        submission_id: Submission whose active judgment owns the dispatch.
        dispatch_id: Dispatch to list.
        page: One-based page number.
        current_user: The Arena administrator (401/403 otherwise).
        session: Open database session.

    Returns:
        The cases fragment.

    Raises:
        HTTPException: 404 when the dispatch does not belong to this submission's
            active judgment.
    """
    active = await _active_judgment(session, submission_id)
    if active is None or not await dispatch_belongs_to_judgment(
        session, domain="arena", dispatch_id=dispatch_id, judgment_id=active[0]
    ):
        raise HTTPException(status_code=404)
    cases = await load_dispatch_cases(session, dispatch_id=dispatch_id, page=page)
    return _html(
        request.app.state.arena_templates.TemplateResponse(
            request,
            "_partials/judge_diagnostics_cases.html",
            {
                "cases": cases,
                "cases_url": str(
                    request.url_for(
                        "arena_submission_diagnostics_cases", submission_id=submission_id, dispatch_id=dispatch_id
                    )
                ),
                "panel_id": f"diagnostics-cases-{dispatch_id}",
                "diagnostics_format_dt": _formatter(current_user),
            },
        )
    )
