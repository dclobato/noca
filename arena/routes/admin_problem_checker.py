#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena judgment-data routes for an output-checker problem's checker.

Uploading stages a candidate (source and language) over any
active checker, which keeps judging until the candidate compiles. Removing
clears both revisions; the problem stays an output-checker problem, refuses
submissions, and is disabled if it was enabled. Download and view serve only
the current active checker, labelled as such.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.admin import require_arena_problem_editor
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.routes.admin_problem_common import flash_auto_disabled, get_problem_or_403
from arena.routes.admin_problem_judgment_urls import judgment_page_url
from arena.services.admin_problem_checker_service import parse_checker_upload, stage_checker_candidate_revision
from arena.services.problem_auto_disable import disable_if_unjudgeable
from shared.enumerations import ProblemValidatorType
from shared.language_configs import default_extension_for_language
from shared.language_registry import highlightjs_language_for_language_id
from shared.services.custom_validator import remove_validator
from shared.services.output_checker import ACTIVE_CHECKER_LABEL, active_checker_source, checker_status_view
from shared.services.valkey_service import enqueue_custom_validator_validation_job

router = APIRouter(prefix="/admin", tags=["arena-admin"])

_NOT_A_CHECKER = "This problem has no output checker."


def _is_checker(problem: ArenaProblem) -> bool:
    """Whether the problem's stored strategy is an output checker."""
    return problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER


@router.post("/problems/{problem_id}/checker", name="arena_admin_problem_checker_upload")
async def arena_admin_problem_checker_upload(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    language_id: str = Form(...),
    source_file: UploadFile = File(...),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Stage and enqueue a checker candidate; every refusal comes before any write."""
    problem = await get_problem_or_403(problem_id, current_user, session)
    page_url = judgment_page_url(request, problem.id, "validator")
    try:
        if not _is_checker(problem):
            raise ValueError("Only an output-checker problem can have an output checker.")
        upload = await parse_checker_upload(
            session,
            language_id=language_id,
            source_file=source_file,
        )
        job = await stage_checker_candidate_revision(session, problem, upload)
    except ValueError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)
    # Commit before enqueueing, so a worker never sees a token that rolled back.
    await session.commit()
    await enqueue_custom_validator_validation_job(request.app.state.valkey_runtime, job)
    flash("Output checker queued for compilation.", FlashCategory.SUCCESS)
    return RedirectResponse(page_url, 303)


@router.post("/problems/{problem_id}/checker/remove", name="arena_admin_problem_checker_remove")
async def arena_admin_problem_checker_remove(
    request: Request,
    problem_id: str,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Clear both revisions; the strategy stays ``checker`` and the problem is disabled."""
    problem = await get_problem_or_403(problem_id, current_user, session)
    page_url = judgment_page_url(request, problem.id, "validator")
    if not _is_checker(problem):
        flash("Only an output-checker problem can have an output checker.", FlashCategory.DANGER)
        return RedirectResponse(page_url, 303)
    if problem.custom_validator is None:
        return RedirectResponse(page_url, 303)
    remove_validator(problem.custom_validator)
    await session.delete(problem.custom_validator)
    disabled_reason = await disable_if_unjudgeable(session, problem)
    await session.commit()
    flash(
        "Output checker removed. The problem accepts no submissions until a new checker compiles.",
        FlashCategory.SUCCESS,
    )
    flash_auto_disabled(flash, problem, disabled_reason)
    return RedirectResponse(page_url, 303)


@router.get("/problems/{problem_id}/checker/source", name="arena_admin_problem_checker_download")
async def arena_admin_problem_checker_download(
    problem_id: str,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download the current active checker source -- never a candidate."""
    problem = await get_problem_or_403(problem_id, current_user, session)
    source = active_checker_source(problem.custom_validator) if _is_checker(problem) else None
    if source is None:
        raise HTTPException(404, _NOT_A_CHECKER)
    filename = f"checker-active-{problem.arena_number}{default_extension_for_language(source.language_id)}"
    return Response(
        content=source.source.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/problems/{problem_id}/checker/source/view",
    response_class=HTMLResponse,
    name="arena_admin_problem_checker_source_view",
)
async def arena_admin_problem_checker_source_view(
    request: Request,
    problem_id: str,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the current active checker source with syntax highlighting."""
    problem = await get_problem_or_403(problem_id, current_user, session)
    source = active_checker_source(problem.custom_validator) if _is_checker(problem) else None
    if source is None:
        raise HTTPException(404, _NOT_A_CHECKER)
    highlight_language = highlightjs_language_for_language_id(source.language_id)
    return HTMLResponse(
        request.app.state.arena_templates.get_template("admin/validator_source.html").render(
            request=request,
            current_user=current_user,
            problem=problem,
            problem_label=str(problem.arena_number),
            source_title=ACTIVE_CHECKER_LABEL.lower(),
            source_heading=f"{ACTIVE_CHECKER_LABEL} source code",
            source_code=source.source,
            highlight_language=highlight_language,
            highlight_language_class=f"language-{highlight_language}",
            highlight_theme_path="highlight/styles/github.min.css",
            highlight_core_path="highlight/highlight.min.js",
            highlight_language_path=(
                None if highlight_language == "plaintext" else f"highlight/languages/{highlight_language}.min.js"
            ),
            highlight_line_numbers_path="highlight/plugins/highlightjs-line-numbers.min.js",
        )
    )


@router.get(
    "/problems/{problem_id}/checker/status",
    response_class=HTMLResponse,
    name="arena_admin_problem_checker_status",
)
async def arena_admin_problem_checker_status(
    request: Request,
    problem_id: str,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the HTMX-polled status of both checker revisions."""
    problem = await get_problem_or_403(problem_id, current_user, session)
    if not _is_checker(problem):
        raise HTTPException(404, _NOT_A_CHECKER)
    return HTMLResponse(
        request.app.state.arena_templates.get_template("admin/_checker_status.html").render(
            request=request,
            problem=problem,
            checker_status=checker_status_view(problem.custom_validator),
        )
    )
