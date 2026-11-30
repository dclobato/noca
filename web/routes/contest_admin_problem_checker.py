#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Contest judgment-data page's output-checker endpoints.

An output-checker problem keeps its strategy whatever happens to its checker:
uploading stages a candidate (source and language) that
replaces the active revision only once it compiles, and removing clears both
revisions while the problem stays a ``checker`` problem that accepts nothing.

Unlike an interactive validator's upload, nothing here touches test cases or
sample interactions: a checker problem shows ordinary sample cases. Download and
view serve only the current active checker, labelled as such, because no
judgment records which checker judged it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select

from shared.enumerations import ProblemValidatorType
from shared.language_configs import default_extension_for_language
from shared.language_registry import highlightjs_language_for_language_id
from shared.services.custom_validator import (
    ValidatorUploadError,
    build_validation_job,
    parse_validator_source,
    stage_candidate,
)
from shared.services.custom_validator import remove_validator as clear_validator
from shared.services.output_checker import (
    ACTIVE_CHECKER_LABEL,
    active_checker_source,
    checker_status_view,
)
from shared.services.valkey_service import enqueue_custom_validator_validation_job
from web.dependencies import ContestAdminContext
from web.models.problem import Problem, ProblemCustomValidator
from web.routes.contest_admin_problem_helpers import _html, _label
from web.routes.contest_admin_problem_judgment_urls import judgment_page_url
from web.routes.contest_judging_fix import JudgingEdit, get_judging_data_context, lock_judging_editor
from web.services.problem_service import get_active_languages, get_problem_in_contest
from web.services.user_read_rate_limit import web_user_read_rate_limit

router = APIRouter(
    prefix="/c/{slug}/admin/problems", tags=["contest_admin_problems"], dependencies=[Depends(web_user_read_rate_limit)]
)

_NOT_A_CHECKER = "This problem has no output checker."


def _is_checker(problem: Problem | None) -> bool:
    """Whether ``problem`` exists and its stored strategy is an output checker."""
    return problem is not None and problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER


@router.post("/{problem_id}/checker", name="upload_problem_output_checker")
async def upload_problem_output_checker(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    language_id: str = Form(...),
    source_file: UploadFile = File(...),
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> RedirectResponse:
    """Stage and enqueue a checker candidate; the active revision keeps judging meanwhile.

    Every refusal is decided before anything is written: no candidate is staged
    with a bad language or source.
    """
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return RedirectResponse(request.url_for("manage_problems", slug=ctx.contest.login_slug), 303)
    page_url = judgment_page_url(request, ctx.contest.login_slug, problem.id, "validator")
    if not _is_checker(problem):
        flash("Only an output-checker problem can have an output checker.", FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)
    active_language_ids = {language.id for language in await get_active_languages(ctx.session)}
    if language_id not in active_language_ids:
        flash("Checker language is not active.", FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)
    try:
        source = parse_validator_source(await source_file.read())
    except ValidatorUploadError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)

    # Lock, then re-read the validator row: the candidate job may have promoted the
    # previous candidate since this request loaded it, and staging onto that stale
    # copy would let the ORM skip fields the promotion already cleared.
    await lock_judging_editor(ctx, problem)
    checker = await ctx.session.scalar(
        select(ProblemCustomValidator)
        .where(ProblemCustomValidator.problem_id == problem.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if checker is None:
        checker = ProblemCustomValidator(problem_id=problem.id, validator_type=problem.validator_type)
        ctx.session.add(checker)
    token = stage_candidate(checker, language_id=language_id, source=source)
    # Commit before enqueueing, so a worker never sees a token that rolled back.
    await ctx.session.commit()
    job = build_validation_job(domain="contest", problem_id=problem.id, candidate_token=token)
    await enqueue_custom_validator_validation_job(request.app.state.valkey_runtime, job)
    flash("Output checker queued for compilation.", FlashCategory.SUCCESS)
    return RedirectResponse(page_url, 303)


@router.post("/{problem_id}/checker/remove", name="remove_problem_output_checker")
async def remove_problem_output_checker(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> RedirectResponse:
    """Clear both revisions; the strategy stays ``checker`` and stale jobs become no-ops."""
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return RedirectResponse(request.url_for("manage_problems", slug=ctx.contest.login_slug), 303)
    page_url = judgment_page_url(request, ctx.contest.login_slug, problem.id, "validator")
    if not _is_checker(problem):
        flash("Only an output-checker problem can have an output checker.", FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)
    edit = JudgingEdit(request, ctx, problem)
    await edit.authorize()
    await ctx.session.refresh(problem, attribute_names=["custom_validator"])
    if problem.custom_validator is not None:
        clear_validator(problem.custom_validator)
        await ctx.session.delete(problem.custom_validator)
        await edit.commit()
    flash(
        "Output checker removed. The problem accepts no submissions until a new checker compiles.",
        FlashCategory.SUCCESS,
    )
    return RedirectResponse(page_url, 303)


@router.get("/{problem_id}/checker/source", name="download_problem_output_checker")
async def download_problem_output_checker(
    problem_id: str,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> Response:
    """Download the current active checker source -- never a candidate."""
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    source = active_checker_source(problem.custom_validator) if problem is not None and _is_checker(problem) else None
    if problem is None or source is None:
        raise HTTPException(404, _NOT_A_CHECKER)
    filename = f"checker-active-{_label(problem.ordinal)}{default_extension_for_language(source.language_id)}"
    return Response(
        content=source.source.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/{problem_id}/checker/source/view",
    response_class=HTMLResponse,
    name="view_problem_output_checker_source",
)
async def view_problem_output_checker_source(
    request: Request,
    problem_id: str,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> HTMLResponse:
    """Render the current active checker source with syntax highlighting."""
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    source = active_checker_source(problem.custom_validator) if problem is not None and _is_checker(problem) else None
    if problem is None or source is None:
        raise HTTPException(404, _NOT_A_CHECKER)
    highlight_language = highlightjs_language_for_language_id(source.language_id)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "admin/problems/validator_source.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "problem": problem,
                "problem_label": _label(problem.ordinal),
                "source_title": ACTIVE_CHECKER_LABEL.lower(),
                "source_heading": f"{ACTIVE_CHECKER_LABEL} source code",
                "source_code": source.source,
                "highlight_language": highlight_language,
                "highlight_language_class": f"language-{highlight_language}",
                "highlight_theme_path": "highlight/styles/github.min.css",
                "highlight_core_path": "highlight/highlight.min.js",
                "highlight_language_path": (
                    None if highlight_language == "plaintext" else f"highlight/languages/{highlight_language}.min.js"
                ),
                "highlight_line_numbers_path": "highlight/plugins/highlightjs-line-numbers.min.js",
            },
        )
    )


@router.get("/{problem_id}/checker/status", response_class=HTMLResponse, name="problem_output_checker_status")
async def problem_output_checker_status(
    request: Request,
    problem_id: str,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> HTMLResponse:
    """Render the HTMX-polled status of both checker revisions."""
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None or not _is_checker(problem):
        raise HTTPException(404, _NOT_A_CHECKER)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "admin/problems/_checker_status.html",
            {
                "contest": ctx.contest,
                "problem": problem,
                "checker_status": checker_status_view(problem.custom_validator),
            },
        )
    )
