#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Failed and held judgments: the operator's list, and preparing a recovery batch from it."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from shared.http_params import PageNumber
from web.dependencies import ContestContext, get_contest_context
from web.routes.contest_admin_problem_helpers import _label
from web.services.judging_service.failure_recovery_prepare import ensure_can_recover, prepare_recovery_batch
from web.services.judging_service.failure_recovery_view import list_failures
from web.services.judging_service.failure_selection import (
    CONDITIONS,
    FailureFilters,
    count_interventions,
)
from web.services.problem_service import get_contest_languages, get_contest_problems
from web.services.user_read_rate_limit import web_user_read_rate_limit

router = APIRouter(
    prefix="/c/{slug}/submissions/failures",
    tags=["contest_failure_recovery"],
    dependencies=[Depends(web_user_read_rate_limit)],
)


def _html(response: object) -> HTMLResponse:
    return cast(HTMLResponse, response)


def parse_filters(problem_id: str, language_id: str, condition: str) -> FailureFilters:
    """Normalize raw query/form values; an unknown condition means no condition filter."""
    return FailureFilters(
        problem_id=problem_id.strip() or None,
        language_id=language_id.strip() or None,
        condition=condition if condition in CONDITIONS else None,
    )


@router.get("", response_class=HTMLResponse, name="failure_recovery_list")
async def view(
    request: Request,
    ctx: ContestContext = Depends(get_contest_context),
    page: PageNumber = 1,
    problem_id: Annotated[str, Query()] = "",
    language_id: Annotated[str, Query()] = "",
    condition: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """List the current failed and held judgments, filterable, with a selection form."""
    ensure_can_recover(ctx.actor, ctx.contest)
    problems = await get_contest_problems(ctx.session, ctx.contest)
    languages = await get_contest_languages(ctx.session, ctx.contest)
    problem_labels = {p.id: f"{_label(p.ordinal)}: {p.title}" for p in problems}
    filters = parse_filters(problem_id, language_id, condition)
    failures = await list_failures(ctx.session, ctx.contest, filters, problem_labels, page=page)
    counts = await count_interventions(ctx.session, ctx.contest)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "submissions/failure_recovery_list.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "failures": failures,
                "counts": counts,
                "problems": problems,
                "problem_labels": problem_labels,
                "languages": languages,
                "filters": filters,
                "filters_active": any((filters.problem_id, filters.language_id, filters.condition)),
                "conditions": CONDITIONS,
            },
        )
    )


@router.post("/prepare", response_class=HTMLResponse, response_model=None, name="failure_recovery_prepare")
async def prepare(
    request: Request,
    flash: FlashDep,
    ctx: ContestContext = Depends(get_contest_context),
    selection: str = Form(""),
    submission_ids: Annotated[list[str], Form()] = [],  # noqa: B006
    problem_id: str = Form(""),
    language_id: str = Form(""),
    condition: str = Form(""),
) -> Response:
    """Fix the selection on the server and show its preview. Nothing is recovered yet."""
    ensure_can_recover(ctx.actor, ctx.contest)
    list_url = str(request.url_for("failure_recovery_list", slug=ctx.contest.login_slug))
    if selection not in ("rows", "all_filtered"):
        flash("Choose which submissions to recover.", FlashCategory.DANGER)
        return RedirectResponse(url=list_url, status_code=303)
    try:
        batch = await prepare_recovery_batch(
            ctx.session,
            ctx.contest,
            ctx.actor,
            filters=parse_filters(problem_id, language_id, condition),
            submission_ids=submission_ids if selection == "rows" else None,
        )
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        flash(str(exc.detail), FlashCategory.DANGER)
        return RedirectResponse(url=list_url, status_code=303)
    await ctx.session.commit()
    return RedirectResponse(
        url=str(request.url_for("failure_recovery_batch", slug=ctx.contest.login_slug, batch_id=batch.id)),
        status_code=303,
    )
