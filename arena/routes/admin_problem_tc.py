#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The single-test-case pages: view, inline edit, download, replace, reorder.

The list-level actions -- add, upload, replace-all, delete, sample toggle -- live
on the judgment-data test-cases page (:mod:`arena.routes.admin_problem_judgment`).
What is left here is everything that concerns *one* case on a page of its own,
because a case can be far too large to edit in a row.

All routes are scoped to ``/admin/problems/{problem_id}/testcases/`` and require
at least ``ARENA_JUDGE`` access. ARENA_JUDGE users may only manage test cases for
their own problems; ARENA_ADMIN users may manage any problem's test cases.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated, Any, Literal, cast

import anyio
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.admin import require_arena_problem_editor
from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from arena.models.arena_users import ArenaUser
from arena.routes.admin_problem_common import flash_auto_disabled
from arena.routes.admin_problem_judgment_reference import _AccessLost, _recheck_owner, recheck_problem_owner
from arena.routes.admin_problem_judgment_urls import judgment_page_url
from arena.routes.admin_problem_tc_row_views import build_testcase_row_views, reference_panel_urls
from arena.services import admin_problem_service, admin_problem_tc_service
from arena.services.admin_problem_case_actions import ProblemVanished, apply_case_action
from arena.services.admin_problem_tc_service import check_inline_size
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.http_params import PG_INT32_MAX
from shared.services.editor_urls import editor_url
from shared.services.locked_testcase_edit import load_locked_testcase_edit_data
from shared.services.locked_testcase_reads import (
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    open_case_reference_file,
    read_unavailable_error,
)
from shared.services.output_limit_flash import flash_output_limit_advisories
from shared.services.pinned_file import pinned_file_response
from shared.services.problem_package.testcase_output_policy import output_policy_for, ships_output
from shared.services.testcase_files import read_checker_case_files, read_testcase_full
from shared.services.testcase_pending_ops import (
    PendingTestCaseOps,
    case_content_from_single_archive,
    inline_edit_content,
    sample_output_change_content,
)
from shared.services.testcase_reference_upload import SAMPLE_OUTPUT_UPLOAD_FIELD, read_sample_output_upload
from shared.tc_zip import build_single_testcase_zip, parse_single_testcase_zip

router = APIRouter(prefix="/admin", tags=["arena-admin"])


def _html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


async def _get_problem_or_403(
    problem_id: str,
    current_user: ArenaUser,
    session: AsyncSession,
) -> ArenaProblem:
    """Fetch a problem and enforce ownership for judges.

    Args:
        problem_id: UUID of the problem to fetch.
        current_user: The authenticated user making the request.
        session: Active async database session.

    Returns:
        ArenaProblem: The fetched problem.

    Raises:
        HTTPException: 404 if problem not found; 403 if a judge accesses another's problem.
    """
    is_admin = current_user.role == ArenaRole.ARENA_ADMIN
    problem = await admin_problem_service.get_problem(session, problem_id, caller_id=current_user.id, is_admin=is_admin)
    if problem is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    return problem


@router.get(
    "/problems/{problem_id}/testcases/{tc_id}/edit",
    response_class=HTMLResponse,
    name="arena_admin_problem_tc_edit",
)
async def admin_problem_tc_edit(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Render the edit form for a single test case."""
    problem = await _get_problem_or_403(problem_id, current_user, session)
    return await _render_testcase_form(request, session, problem, tc_id, current_user)


async def _render_testcase_form(
    request: Request,
    session: AsyncSession,
    problem: ArenaProblem,
    tc_id: str,
    current_user: ArenaUser,
    *,
    submitted: dict[str, str | bool] | None = None,
    errors: list[str] | None = None,
) -> HTMLResponse:
    """Render the existing case or echo the rejected form without changing it."""
    problem_id = problem.id
    templates = request.app.state.arena_templates

    try:
        locked = await load_locked_testcase_edit_data(
            session,
            domain="arena",
            problem_id=problem_id,
            tc_id=tc_id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            load_inline_content=submitted is None,
            recheck=recheck_problem_owner(session, problem, current_user),
        )
    except (TestCaseNotPublic, _AccessLost) as exc:
        raise HTTPException(status_code=404, detail="Test case not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc

    reference_panel: dict[str, Any] = (
        {"reference": locked.reference_preview, **reference_panel_urls(request, problem_id, locked.id)}
        if locked.validator_type is ProblemValidatorType.OUTPUT_CHECKER
        else {}
    )

    return _html(
        templates.TemplateResponse(
            request,
            "admin/problem_tc_form.html",
            {
                "problem": problem,
                "tc": locked,
                "interactive": locked.validator_type is ProblemValidatorType.INTERACTIVE,
                "output_policy": output_policy_for(locked.validator_type).value,
                "offline": locked.offline,
                "input_size_bytes": locked.input_size_bytes,
                "output_size_bytes": locked.output_size_bytes,
                "download_url": str(
                    request.url_for("arena_admin_problem_tc_download", problem_id=problem_id, tc_id=locked.id)
                ),
                "replace_url": str(
                    request.url_for("arena_admin_problem_tc_replace", problem_id=problem_id, tc_id=locked.id)
                ),
                "form": submitted
                if submitted is not None
                else {
                    "input_content": locked.input_content,
                    "output_content": locked.output_content,
                    "explanation": locked.explanation or "",
                    "is_sample": locked.is_sample,
                },
                "back_url": editor_url(
                    request.url_for("arena_admin_problem_judgment_cases", problem_id=problem_id).path,
                    anchor=f"tc-{locked.id}",
                ),
                "current_user": current_user,
                "errors": errors or [],
                **reference_panel,
            },
            status_code=422 if errors else 200,
        )
    )


@router.post(
    "/problems/{problem_id}/testcases/{tc_id}/edit",
    name="arena_admin_problem_tc_update",
)
async def admin_problem_tc_update(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    input_content: str = Form(""),
    output_content: str = Form(""),
    explanation: str = Form(""),
    is_sample: bool = Form(False),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Submit updates to a single test case."""
    problem = await _get_problem_or_403(problem_id, current_user, session)
    edit_url = judgment_page_url(request, problem_id)
    tc = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem.id)
    if tc is None:
        raise HTTPException(status_code=404, detail="Test case not found")
    sample_error = None
    if problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        form = await request.form()
        if "input_content" not in form:
            sample_error = "A test case requires an input."
        elif is_sample and "output_content" not in form:
            sample_error = "A sample test case requires output."
    content = inline_edit_content(
        input_text=input_content,
        output_text=output_content,
        explanation=explanation,
        is_sample=is_sample,
        output_policy=output_policy_for(problem.validator_type),
    )
    if errors := [error for error in (sample_error, *content.explanation_errors) if error]:
        return await _render_testcase_form(
            request,
            session,
            problem,
            tc.id,
            current_user,
            submitted={
                "input_content": input_content,
                "output_content": output_content,
                "explanation": explanation,
                "is_sample": is_sample,
            },
            errors=errors,
        )
    ordinal = tc.ordinal
    # An inline edit and an offline ZIP replace are the same operation on the same
    # row, so they take the same path: the case is replaced in place, in staging.
    try:
        check_inline_size(content.input_bytes, content.output_bytes)
        outcome = await apply_case_action(
            session,
            problem,
            PendingTestCaseOps(replacements={tc_id: content}),
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        )
        flash_output_limit_advisories(flash, outcome.advisories)
        flash_auto_disabled(flash, problem, outcome.disabled_reason)
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return RedirectResponse(url=request.url_for("arena_admin_problem_list"), status_code=303)
    except ValueError as exc:
        # A failed staged commit rolls back and expires ORM attributes. Reload
        # explicitly before rendering; expired lazy reads cannot run in Jinja.
        await session.refresh(current_user)
        problem = await _get_problem_or_403(problem_id, current_user, session)
        tc = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem_id)
        if tc is None:
            raise HTTPException(status_code=404, detail="Test case not found") from exc
        return await _render_testcase_form(
            request,
            session,
            problem,
            tc.id,
            current_user,
            submitted={
                "input_content": input_content,
                "output_content": output_content,
                "explanation": explanation,
                "is_sample": is_sample,
            },
            errors=[str(exc) or "Problem not found."],
        )
    flash(f"Test case #{ordinal} updated.", FlashCategory.SUCCESS)
    return RedirectResponse(url=editor_url(edit_url, anchor=f"tc-{tc_id}"), status_code=303)


@router.post(
    "/problems/{problem_id}/testcases/{tc_id}/move",
    response_class=HTMLResponse,
    name="arena_admin_problem_tc_move",
)
async def admin_problem_tc_move(
    request: Request,
    problem_id: str,
    tc_id: str,
    new_ordinal: int = Query(..., ge=1, le=PG_INT32_MAX),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Move a test case to a new ordinal and return the refreshed list partial."""
    problem = await _get_problem_or_403(problem_id, current_user, session)
    tc = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem.id)
    if tc is None:
        raise HTTPException(status_code=404, detail="Test case not found")

    # Reordering permutes files, so it goes through staging like every other
    # file-touching action. It used to permute the live directory first and commit
    # afterwards, which left permuted files against unpermuted rows on a failure.
    current = await admin_problem_tc_service.list_testcases(session, problem.id)
    try:
        await apply_case_action(
            session,
            problem,
            PendingTestCaseOps(order=_reordered_ids(current, tc_id, new_ordinal)),
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        )
    except (ValueError, ProblemVanished) as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Problem not found.") from exc
    test_cases = await admin_problem_tc_service.list_testcase_views(
        session,
        problem.id,
        settings.PROBLEM_TESTCASE_DIR,
        checker=problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER,
    )
    rows = build_testcase_row_views(request, problem.id, test_cases)
    templates = request.app.state.arena_templates
    is_interactive = problem.validator_type is ProblemValidatorType.INTERACTIVE
    return _html(
        templates.TemplateResponse(
            request,
            "_partials/testcase_list_table.html",
            {
                "rows": rows,
                "is_edit_allowed": True,
                "interactive": is_interactive,
            },
        )
    )


@router.get(
    "/problems/{problem_id}/testcases/{tc_id}/download",
    name="arena_admin_problem_tc_download",
)
async def admin_problem_tc_download(
    request: Request,
    problem_id: str,
    tc_id: str,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
    file: Literal["output"] | None = None,
) -> Response:
    """Download a single test case as a ZIP (``input.txt`` / ``output.txt``)."""
    problem = await _get_problem_or_403(problem_id, current_user, session)
    tc = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem.id)
    if tc is None:
        raise HTTPException(status_code=404, detail="Test case not found")

    checker = problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    if file == "output":
        if not checker:
            raise HTTPException(status_code=404, detail="Not found")
        try:
            pinned = await open_case_reference_file(
                session,
                domain="arena",
                problem_id=problem_id,
                test_case_id=tc_id,
                testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                recheck=_recheck_owner(session, problem, current_user),
                sample_output=True,
            )
        except (TestCaseNotPublic, _AccessLost) as exc:
            raise HTTPException(status_code=404, detail="Not found") from exc
        except TestCaseReadUnavailable as exc:
            raise read_unavailable_error() from exc
        return pinned_file_response(pinned)

    if checker:
        try:
            input_bytes, output_bytes, reference = await anyio.to_thread.run_sync(
                partial(
                    read_checker_case_files,
                    problem_id,
                    tc.ordinal,
                    settings.PROBLEM_TESTCASE_DIR,
                    is_sample=tc.is_sample,
                    has_reference=tc.reference_size_bytes is not None,
                )
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail="A configured test-case file is missing") from exc
    else:
        input_text, output_text = await anyio.to_thread.run_sync(
            read_testcase_full, problem_id, tc.ordinal, settings.PROBLEM_TESTCASE_DIR
        )
        input_bytes = input_text.encode("utf-8")
        output_bytes = (
            output_text.encode("utf-8")
            if ships_output(output_policy_for(problem.validator_type), is_sample=tc.is_sample)
            else None
        )
        reference = None
    zip_bytes = build_single_testcase_zip(
        input_bytes, output_bytes, tc.explanation, checker=checker, reference_bytes=reference
    )
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="tc-{tc.ordinal:03d}.zip"'},
    )


@router.post(
    "/problems/{problem_id}/testcases/{tc_id}/replace",
    name="arena_admin_problem_tc_replace",
)
async def admin_problem_tc_replace(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    zip_file: UploadFile | None = File(None),
    sample_output_file: Annotated[UploadFile | None, File(alias=SAMPLE_OUTPUT_UPLOAD_FIELD)] = None,
    make_sample: Annotated[bool, Form()] = False,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Replace a single test case from an uploaded single-case ZIP (shared archive ceilings apply)."""
    problem = await _get_problem_or_403(problem_id, current_user, session)
    tc = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem.id)
    if tc is None:
        raise HTTPException(status_code=404, detail="Test case not found")

    if (zip_file is None) == (sample_output_file is None):
        flash("Choose one test-case ZIP or sample output file.", FlashCategory.DANGER)
        return _tab_redirect(request, problem_id, tc_id)

    policy = output_policy_for(problem.validator_type)
    try:
        if sample_output_file is not None:
            content = sample_output_change_content(
                await read_sample_output_upload(sample_output_file), make_sample=make_sample
            )
            warnings = []
        else:
            assert zip_file is not None
            single = parse_single_testcase_zip(await zip_file.read(), output_policy=policy)
            content = case_content_from_single_archive(
                single, interactive=problem.validator_type is ProblemValidatorType.INTERACTIVE
            )
            warnings = single.warnings
    except ValueError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return _tab_redirect(request, problem_id, tc_id)

    ordinal = tc.ordinal
    ops = PendingTestCaseOps(replacements={tc_id: content})
    try:
        outcome = await apply_case_action(
            session,
            problem,
            ops,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=_recheck_owner(session, problem, current_user) if sample_output_file is not None else None,
        )
        flash_output_limit_advisories(flash, outcome.advisories)
        flash_auto_disabled(flash, problem, outcome.disabled_reason)
    except (ValueError, ProblemVanished, _AccessLost) as exc:
        flash(str(exc) or "Problem not found.", FlashCategory.DANGER)
        return _tab_redirect(request, problem_id, tc_id)
    for warning in warnings:
        flash(warning.message, FlashCategory.WARNING)
    if sample_output_file is not None:
        flash(f"Sample output of test case #{ordinal} saved.", FlashCategory.SUCCESS)
    else:
        flash(f"Test case #{ordinal} replaced.", FlashCategory.SUCCESS)
    return _tab_redirect(request, problem_id, tc_id)


def _reordered_ids(test_cases: list[ArenaTestCase], tc_id: str, new_ordinal: int) -> tuple[str, ...]:
    """Return every case id in the order a move leaves them in.

    Expressing a move as the resulting *order* rather than as a file permutation
    is what lets it share the staged swap with every other action: the planner
    renumbers, and ``materialize`` performs the renames inside staging.

    Raises:
        ValueError: If ``tc_id`` names no case of this problem.
    """
    ordered = sorted(test_cases, key=lambda item: (item.ordinal, item.id))
    current_index = next((index for index, item in enumerate(ordered) if item.id == tc_id), None)
    if current_index is None:
        raise ValueError("Test case not found.")
    moving = ordered.pop(current_index)
    ordered.insert(max(0, min(new_ordinal - 1, len(ordered))), moving)
    return tuple(item.id for item in ordered)


def _tab_redirect(request: Request, problem_id: str, tc_id: str | None = None) -> RedirectResponse:
    """Return the editor redirect these retained endpoints always answer with.

    Success or failure, the operator lands on the Test cases tab: nothing in the
    editor points here any more, so someone who reaches one of these directly
    should still end up looking at what it changed -- or did not.
    """
    url = judgment_page_url(request, problem_id)
    return RedirectResponse(
        url=url if tc_id is None else editor_url(url, anchor=f"tc-{tc_id}"),
        status_code=303,
    )
