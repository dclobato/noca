#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The single-test-case actions: inline edit, download, replace, reorder.

The list-level actions -- add, upload, replace-all, delete, sample toggle -- live
on the judgment-data test-cases page
(:mod:`web.routes.contest_admin_problem_judgment_tc`). What is left here is
everything that concerns *one* case, which gets a page of its own because a case
can be far too large to edit in a row.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep

from shared.enumerations import ProblemValidatorType
from shared.http_params import PG_INT32_MAX
from shared.services.custom_validator import status_view
from shared.services.editor_urls import editor_url
from shared.services.locked_testcase_reads import (
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    open_case_reference_file,
    read_unavailable_error,
)
from shared.services.output_limit_flash import flash_output_limit_advisories
from shared.services.pinned_file import pinned_file_response
from shared.services.problem_package.testcase_output_policy import output_policy_for, ships_output
from shared.services.problem_save_errors import PendingOpsError
from shared.services.testcase_files import read_checker_case_files, read_testcase_full
from shared.services.testcase_pending_ops import (
    PendingTestCaseOps,
    case_content_from_single_archive,
    inline_edit_content,
    sample_output_change_content,
)
from shared.services.testcase_reference_upload import SAMPLE_OUTPUT_UPLOAD_FIELD, read_sample_output_upload
from shared.tc_zip import (
    MAX_INLINE_TESTCASE_BYTES,
    build_single_testcase_zip,
    inline_oversized_side,
    parse_single_testcase_zip,
)
from web.config import settings
from web.dependencies import ContestAdminContext
from web.models.problem import ProblemTestCase
from web.routes.contest_admin_problem_helpers import (
    _html,
    _redirect,
    build_testcase_row_views,
    load_testcase_row_previews,
)
from web.routes.contest_admin_problem_judgment_urls import judgment_page_url
from web.routes.contest_admin_problem_tc_pages import render_test_case_form
from web.routes.contest_judging_fix import apply_judging_case_action, editor_fix_allowed, get_judging_data_context
from web.routes.contest_problem_access import contest_access_recheck, lock_web_problem_data
from web.services.problem_case_actions import ProblemVanished
from web.services.problem_service import (
    get_problem_in_contest,
)

router = APIRouter(prefix="/c/{slug}/admin/problems", tags=["contest_admin_problems"])


def _inline_size_error(input_bytes: bytes, output_bytes: bytes | None) -> str | None:
    """Return an error message if either inline side exceeds the gate threshold."""
    limit_kb = MAX_INLINE_TESTCASE_BYTES // 1024
    oversized = inline_oversized_side(input_bytes, output_bytes)
    if oversized == "input":
        return f"Input exceeds the {limit_kb} KB inline-edit limit; edit this case offline via download/replace."
    if oversized == "output":
        return f"Output exceeds the {limit_kb} KB inline-edit limit; edit this case offline via download/replace."
    return None


def _testcase_edit_return_url(request: Request, slug: str, problem_id: str, tc_id: str) -> str:
    """Build the problem edit URL anchored to an edited test-case row."""
    return editor_url(judgment_page_url(request, slug, problem_id), anchor=f"tc-{tc_id}")


def _testcase_file_ordinal_map(test_cases: list[ProblemTestCase], tc_id: str, new_ordinal: int) -> dict[int, int]:
    """Map current testcase file ordinals to final ordinals for a move."""
    ordered_test_cases = sorted(test_cases, key=lambda item: (item.ordinal, item.id))
    current_index = next((index for index, item in enumerate(ordered_test_cases) if item.id == tc_id), None)
    if current_index is None:
        raise ValueError("Test case not found.")

    moving_test_case = ordered_test_cases.pop(current_index)
    destination_index = max(0, min(new_ordinal - 1, len(ordered_test_cases)))
    ordered_test_cases.insert(destination_index, moving_test_case)
    return {item.ordinal: ordinal for ordinal, item in enumerate(ordered_test_cases, start=1)}


def _reordered_ids(test_cases: list[ProblemTestCase], tc_id: str, new_ordinal: int) -> tuple[str, ...]:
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


# ---------------------------------------------------------------------------
# Upload test case ZIP (replaces all existing)
# ---------------------------------------------------------------------------


@router.post("/{problem_id}/test-cases/{tc_id}/edit", name="edit_test_case")
async def edit_test_case(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
    tc_in: str = Form(""),
    tc_out: str = Form(""),
    explanation: str = Form(""),
    is_sample: str | None = Form(None),
) -> Response:
    edit_url = judgment_page_url(request, ctx.contest.login_slug, problem_id)

    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(edit_url)

    tc = next((t for t in problem.test_cases if t.id == tc_id), None)
    if tc is None:
        flash("Test case not found.", FlashCategory.DANGER)
        return _redirect(edit_url)

    sample_error = None
    if problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        form = await request.form()
        if "tc_in" not in form:
            sample_error = "A test case requires an input."
        elif is_sample is not None and "tc_out" not in form:
            sample_error = "A sample test case requires output."
    content = inline_edit_content(
        input_text=tc_in,
        output_text=tc_out,
        explanation=explanation,
        is_sample=is_sample is not None,
        output_policy=output_policy_for(problem.validator_type),
    )
    size_error = _inline_size_error(content.input_bytes, content.output_bytes)
    exp_error = "; ".join(content.explanation_errors)
    if errors := [error for error in (exp_error, size_error, sample_error) if error]:
        return await render_test_case_form(
            request,
            problem_id,
            tc_id,
            ctx,
            submitted={
                "tc_in": tc_in,
                "tc_out": tc_out,
                "explanation": explanation,
                "is_sample": is_sample is not None,
            },
            errors=errors,
        )
    ops = PendingTestCaseOps(replacements={tc_id: content})
    try:
        advisories = await apply_judging_case_action(
            request, ctx, problem, ops, testcase_dir=settings.PROBLEM_TESTCASE_DIR
        )
        flash_output_limit_advisories(flash, advisories)
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(edit_url)
    except PendingOpsError as exc:
        # The action named a case that was deleted before it could take the
        # lock. A stated refusal, not a 500.
        flash(str(exc), FlashCategory.DANGER)
        return _redirect(edit_url)
    flash("Test case updated successfully.", FlashCategory.SUCCESS)
    return _redirect(_testcase_edit_return_url(request, ctx.contest.login_slug, problem_id, tc_id))


@router.post(
    "/{problem_id}/test-cases/{tc_id}/move",
    response_class=HTMLResponse,
    response_model=None,
    name="move_test_case_route",
)
async def move_test_case_route(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    direction: str | None = Query(None),
    new_ordinal: int | None = Query(None, le=PG_INT32_MAX),
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> HTMLResponse | RedirectResponse:
    edit_url = judgment_page_url(request, ctx.contest.login_slug, problem_id)

    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(edit_url)

    tc = next((t for t in problem.test_cases if t.id == tc_id), None)
    if tc is None:
        flash("Test case not found.", FlashCategory.DANGER)
        return _redirect(edit_url)

    if new_ordinal is None:
        if direction == "up":
            new_ordinal = tc.ordinal - 1
        elif direction == "down":
            new_ordinal = tc.ordinal + 1
        else:
            raise HTTPException(status_code=400, detail="Provide new_ordinal or direction=up|down.")

    testcase_dir = settings.PROBLEM_TESTCASE_DIR

    # Reordering permutes files, so it goes through staging like every other
    # file-touching action. It used to permute the live directory first and commit
    # afterwards, which left permuted files against unpermuted rows on a failure.
    try:
        await apply_judging_case_action(
            request,
            ctx,
            problem,
            PendingTestCaseOps(order=_reordered_ids(list(problem.test_cases), tc.id, new_ordinal)),
            testcase_dir=testcase_dir,
        )
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(edit_url)
    except PendingOpsError as exc:
        # The action named a case that was deleted before it could take the
        # lock. A stated refusal, not a 500.
        flash(str(exc), FlashCategory.DANGER)
        return _redirect(edit_url)

    # Reload and return the HTMX partial
    await lock_web_problem_data(
        ctx.session,
        ctx.contest,
        problem.id,
        recheck=contest_access_recheck(ctx.session, ctx.contest, ctx.actor, require_judging_editor=True),
    )
    templates = request.app.state.templates
    await ctx.session.refresh(problem, attribute_names=["test_cases"])
    testcase_previews, checker_previews = await load_testcase_row_previews(problem, testcase_dir)

    return _html(
        templates.TemplateResponse(
            request,
            "admin/problems/testcases_table.html",
            {
                "request": request,
                "contest": ctx.contest,
                "current_user": ctx.actor,
                "problem": problem,
                "rows": build_testcase_row_views(
                    request, ctx.contest, list(problem.test_cases), testcase_previews, checker_previews
                ),
                "is_edit_allowed": editor_fix_allowed(ctx),
                "validator_status": status_view(problem.custom_validator),
                "is_interactive": problem.validator_type is ProblemValidatorType.INTERACTIVE,
            },
        )
    )


# ---------------------------------------------------------------------------
# Single test-case download / replace (offline round-trip for large cases)
# ---------------------------------------------------------------------------


@router.get("/{problem_id}/test-cases/{tc_id}/download", name="download_test_case")
async def download_test_case(
    request: Request,
    problem_id: str,
    tc_id: str,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
    file: Literal["output"] | None = None,
) -> Response:
    """Download a single test case as a ZIP (``input.txt`` / ``output.txt``)."""
    await lock_web_problem_data(
        ctx.session,
        ctx.contest,
        problem_id,
        recheck=contest_access_recheck(ctx.session, ctx.contest, ctx.actor, require_judging_editor=True),
    )
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    tc = next((t for t in problem.test_cases if t.id == tc_id), None)
    if tc is None:
        raise HTTPException(status_code=404, detail="Test case not found")

    checker = problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    if file == "output":
        if not checker:
            raise HTTPException(status_code=404, detail="Not found")
        try:
            pinned = await open_case_reference_file(
                ctx.session,
                domain="contest",
                problem_id=problem_id,
                test_case_id=tc_id,
                testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                recheck=contest_access_recheck(ctx.session, ctx.contest, ctx.actor, require_judging_editor=True),
                sample_output=True,
            )
        except TestCaseNotPublic as exc:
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


@router.post("/{problem_id}/test-cases/{tc_id}/replace", name="replace_test_case")
async def replace_test_case(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
    zip_file: UploadFile | None = File(None),
    sample_output_file: Annotated[UploadFile | None, File(alias=SAMPLE_OUTPUT_UPLOAD_FIELD)] = None,
    make_sample: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    """Replace a single test case from a single-case ZIP upload (shared archive ceilings apply)."""
    # Every outcome returns to the Test cases tab, success or failure: this
    # endpoint is no longer reachable from the editor, and an operator who reaches
    # it directly should still land on the list it changed -- or did not.
    tc_edit_url = _tab_url(request, ctx.contest.login_slug, problem_id, tc_id)

    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(tc_edit_url)
    tc = next((t for t in problem.test_cases if t.id == tc_id), None)
    if tc is None:
        flash("Test case not found.", FlashCategory.DANGER)
        return _redirect(tc_edit_url)

    if (zip_file is None) == (sample_output_file is None):
        flash("Choose one test-case ZIP or sample output file.", FlashCategory.DANGER)
        return _redirect(tc_edit_url)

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
        return _redirect(tc_edit_url)

    ordinal = tc.ordinal
    ops = PendingTestCaseOps(replacements={tc_id: content})
    try:
        advisories = await apply_judging_case_action(
            request,
            ctx,
            problem,
            ops,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        )
        flash_output_limit_advisories(flash, advisories)
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return _redirect(tc_edit_url)
    except PendingOpsError as exc:
        # The action named a case that was deleted before it could take the
        # lock. A stated refusal, not a 500.
        flash(str(exc), FlashCategory.DANGER)
        return _redirect(tc_edit_url)
    for warning in warnings:
        flash(warning.message, FlashCategory.WARNING)
    if sample_output_file is not None:
        flash(f"Sample output of test case #{ordinal} saved.", FlashCategory.SUCCESS)
    else:
        flash(f"Test case #{ordinal} replaced.", FlashCategory.SUCCESS)
    return _redirect(tc_edit_url)


def _tab_url(request: Request, slug: str, problem_id: str, tc_id: str | None = None) -> str:
    """Return the editor URL these retained endpoints send the operator back to.

    Every outcome, success or failure, lands on the Test cases tab: these routes
    are no longer reachable from the editor UI, and an operator who reaches one
    directly should still end up looking at what it changed -- or did not.
    """
    url = judgment_page_url(request, slug, problem_id)
    return url if tc_id is None else editor_url(url, anchor=f"tc-{tc_id}")
