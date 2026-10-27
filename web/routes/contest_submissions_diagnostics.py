#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Judge diagnostics history on the Contest submission review page (#340, #347).

Shown for interactive and standard problems alike; interactive-only measures
read "Not applicable" on standard judgments.

The review page embeds the summary; these routes serve the "Refresh" summary
fragment and one page of a dispatch's cases. Both enforce the same audience as
the review page itself (Uberadmin, contest admin, judge), so hiding the section
is never the only guard.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import selectinload

from shared.enumerations import JudgmentStatus, RoleEnum, Verdict
from shared.http_params import PageNumber
from shared.services.judge_diagnostics_model import JudgmentDiagnostics
from shared.services.judge_diagnostics_view import (
    build_judgment_diagnostics,
    dispatch_belongs_to_judgment,
    load_dispatch_cases,
)
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.models import Submission, SubmissionJudgment
from web.routes.contest_submissions_helpers import _html, load_submission_in_contest
from web.services.judgment_utils import get_active_judgment

router = APIRouter(prefix="/c/{slug}/submissions", tags=["contest_submissions"])

DIAGNOSTICS_ROLES = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE)


def format_utc(value: datetime) -> str:
    """Render a timestamp in UTC with its zone named, as the Contest admin pages do."""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def diagnostics_judgment(submission: Submission) -> SubmissionJudgment | None:
    """Return the judgment whose diagnostics the page shows.

    The newest judgment that a rejudge has not superseded. Unlike the review
    page's active judgment, an internal failure (``FAILED``) still counts, so
    its history stays visible after the failure (#340).

    Args:
        submission: Submission with its judgments loaded.

    Returns:
        The judgment, or ``None`` when every judgment was superseded.
    """
    candidates = [judgment for judgment in submission.judgments if judgment.status != JudgmentStatus.SUPERSEDED]
    return max(candidates, key=lambda judgment: judgment.created_at) if candidates else None


def transcript_shown(submission: Submission, judgment: SubmissionJudgment) -> bool:
    """Report whether the review page renders this judgment's retained conversation.

    Mirrors the review page: it shows the active judgment's attempts unless that
    judgment was accepted.
    """
    active = get_active_judgment(submission)
    return active is not None and active.id == judgment.id and judgment.final_verdict != Verdict.AC


async def build_review_diagnostics_context(
    request: Request, ctx: ContestContext, submission: Submission
) -> dict[str, Any]:
    """Build the template context for the review page's diagnostics section.

    Args:
        request: Current request, for URL building.
        ctx: Contest context of an actor already allowed on the review page.
        submission: Submission with problem and judgments loaded.

    Returns:
        The context keys, or an empty mapping when the section does not apply.
    """
    if ctx.actor.role not in DIAGNOSTICS_ROLES:
        return {}
    judgment = diagnostics_judgment(submission)
    if judgment is None:
        return {}
    diagnostics = await build_judgment_diagnostics(ctx.session, domain="contest", judgment_id=judgment.id)
    if diagnostics is None:
        return {}
    return _context(request, ctx, submission.id, diagnostics) | {
        "diagnostics_transcript_shown": transcript_shown(submission, judgment)
    }


def _context(
    request: Request, ctx: ContestContext, submission_id: str, diagnostics: JudgmentDiagnostics
) -> dict[str, Any]:
    """Return the variables the summary partial expects."""
    slug = ctx.contest.login_slug
    return {
        "diagnostics": diagnostics,
        "diagnostics_format_dt": format_utc,
        "diagnostics_summary_url": str(
            request.url_for("submission_diagnostics_summary", slug=slug, submission_id=submission_id)
        ),
        "diagnostics_case_urls": {
            dispatch.id: str(
                request.url_for(
                    "submission_diagnostics_cases", slug=slug, submission_id=submission_id, dispatch_id=dispatch.id
                )
            )
            for dispatch in diagnostics.dispatches
        },
    }


async def _authorized_judgment(ctx: ContestContext, submission_id: str) -> tuple[Submission, SubmissionJudgment]:
    """Load the submission and its diagnostics judgment for an allowed actor.

    Raises:
        HTTPException: 403 for an actor outside the diagnostics audience, 404 when
            the submission is not one of this contest or has no judgment.
    """
    ensure_allowed_role(ctx.actor, DIAGNOSTICS_ROLES)
    submission = await load_submission_in_contest(
        ctx.session,
        submission_id,
        ctx.contest.id,
        selectinload(Submission.problem),
        selectinload(Submission.judgments),
    )
    if submission is None:
        raise HTTPException(status_code=404)
    judgment = diagnostics_judgment(submission)
    if judgment is None:
        raise HTTPException(status_code=404)
    return submission, judgment


@router.get(
    "/{submission_id}/diagnostics/summary",
    response_class=HTMLResponse,
    name="submission_diagnostics_summary",
)
async def diagnostics_summary(
    request: Request,
    submission_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> HTMLResponse:
    """Render the diagnostics summary fragment (the section's "Refresh").

    Args:
        request: Current request.
        submission_id: Submission whose judgment is summarized.
        ctx: Contest context with the authenticated actor.

    Returns:
        The summary fragment.

    Raises:
        HTTPException: 403 outside the diagnostics audience; 404 for an unknown,
            or foreign submission.
    """
    submission, judgment = await _authorized_judgment(ctx, submission_id)
    diagnostics = await build_judgment_diagnostics(ctx.session, domain="contest", judgment_id=judgment.id)
    if diagnostics is None:
        raise HTTPException(status_code=404)
    # Refresh replaces only the summary; the conversation on the page is the one
    # loaded with the page, so the summary must not claim the current one is below.
    context = _context(request, ctx, submission.id, diagnostics) | {"diagnostics_refreshed": True}
    return _html(
        request.app.state.templates.TemplateResponse(request, "_partials/judge_diagnostics_summary.html", context)
    )


@router.get(
    "/{submission_id}/diagnostics/dispatches/{dispatch_id}/cases",
    response_class=HTMLResponse,
    name="submission_diagnostics_cases",
)
async def diagnostics_cases(
    request: Request,
    submission_id: str,
    dispatch_id: str,
    page: PageNumber = 1,
    ctx: ContestContext = Depends(get_contest_context),
) -> HTMLResponse:
    """Render one page of a dispatch's case attempts.

    Args:
        request: Current request.
        submission_id: Submission whose judgment owns the dispatch.
        dispatch_id: Dispatch to list.
        page: One-based page number.
        ctx: Contest context with the authenticated actor.

    Returns:
        The cases fragment.

    Raises:
        HTTPException: 403 outside the diagnostics audience; 404 when the dispatch
            does not belong to this submission's diagnostics judgment.
    """
    _submission, judgment = await _authorized_judgment(ctx, submission_id)
    if not await dispatch_belongs_to_judgment(
        ctx.session, domain="contest", dispatch_id=dispatch_id, judgment_id=judgment.id
    ):
        raise HTTPException(status_code=404)
    cases = await load_dispatch_cases(ctx.session, dispatch_id=dispatch_id, page=page)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "_partials/judge_diagnostics_cases.html",
            {
                "cases": cases,
                "cases_url": str(
                    request.url_for(
                        "submission_diagnostics_cases",
                        slug=ctx.contest.login_slug,
                        submission_id=submission_id,
                        dispatch_id=dispatch_id,
                    )
                ),
                "panel_id": f"diagnostics-cases-{dispatch_id}",
                "diagnostics_format_dt": format_utc,
            },
        )
    )
