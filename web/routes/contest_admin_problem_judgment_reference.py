#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Managing one output-checker case's reference output on its own.

Download, upload/replace and remove the ``.out`` of one checker case without
touching its input, sample flag or explanation. Before these routes, the only way
to change a reference was to replace the whole case from a ZIP.

Changes use the same edit and rejudge transaction as other case actions.
Downloads pin the validated file under the problem's publication lock.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select

from shared.db_schema import test_cases
from shared.enumerations import ProblemValidatorType
from shared.services.editor_urls import editor_url
from shared.services.locked_testcase_reads import (
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    open_case_reference_file,
    read_unavailable_error,
)
from shared.services.pinned_file import pinned_file_response
from shared.services.problem_save_errors import PendingOpsError
from shared.services.testcase_pending_ops import PendingTestCaseOps, reference_change_content
from shared.services.testcase_reference_upload import REFERENCE_UPLOAD_FIELD, read_reference_upload
from web.config import settings
from web.dependencies import ContestAdminContext
from web.models.problem import Problem
from web.routes.contest_admin_problem_helpers import _editable_problem, _redirect
from web.routes.contest_admin_problem_judgment_urls import judgment_page_url
from web.routes.contest_judging_fix import apply_judging_case_action, get_judging_data_context
from web.routes.contest_problem_access import contest_access_recheck
from web.services.problem_case_actions import ProblemVanished
from web.services.problem_service import get_problem_in_contest

router = APIRouter(prefix="/c/{slug}/admin/problems", tags=["contest_admin_problems"])

_REFERENCE_PATH = "/{problem_id}/judgment/test-cases/{tc_id}/reference"


def _require_checker(problem: Problem) -> None:
    """Answer ``404`` for a problem that is not an output checker."""
    if problem.validator_type is not ProblemValidatorType.OUTPUT_CHECKER:
        raise HTTPException(status_code=404, detail="Not found")


def _back(request: Request, ctx: ContestAdminContext, problem_id: str, tc_id: str, return_to: str) -> RedirectResponse:
    """Redirect to the case's edit page, or to its row on the test-cases page."""
    slug = ctx.contest.login_slug
    if return_to == "edit":
        return _redirect(str(request.url_for("edit_test_case_form", slug=slug, problem_id=problem_id, tc_id=tc_id)))
    page_url = judgment_page_url(request, slug, problem_id, "test-cases")
    return _redirect(editor_url(page_url, anchor=f"tc-{tc_id}"))


async def _change_reference(
    request: Request,
    flash: FlashDep,
    ctx: ContestAdminContext,
    problem_id: str,
    tc_id: str,
    return_to: str,
    upload: UploadFile | None,
) -> RedirectResponse:
    """Set (``upload``) or remove (``None``) one case's reference output."""
    problem = await _editable_problem(ctx, problem_id, flash)
    if problem is None:
        return _redirect(judgment_page_url(request, ctx.contest.login_slug, problem_id, "test-cases"))
    _require_checker(problem)
    test_case = next((item for item in problem.test_cases if item.id == tc_id), None)
    if test_case is None:
        raise HTTPException(status_code=404, detail="Test case not found")
    ordinal = test_case.ordinal
    try:
        output_bytes = await read_reference_upload(upload) if upload is not None else None
        await apply_judging_case_action(
            request,
            ctx,
            problem,
            PendingTestCaseOps(replacements={tc_id: reference_change_content(output_bytes)}),
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
        )
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return _back(request, ctx, problem_id, tc_id, return_to)
    except PendingOpsError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return _back(request, ctx, problem_id, tc_id, return_to)
    verb = "saved" if upload is not None else "removed"
    # A reorder committed while this request waited may have moved the case: name
    # it by the ordinal it has now, not the one loaded before the lock.
    current = await ctx.session.scalar(select(test_cases.c.ordinal).where(test_cases.c.id == tc_id))
    flash(f"Reference output of test case #{current or ordinal} {verb}.", FlashCategory.SUCCESS)
    return _back(request, ctx, problem_id, tc_id, return_to)


@router.get(_REFERENCE_PATH, name="problem_judgment_reference_download")
async def problem_judgment_reference_download(
    problem_id: str,
    tc_id: str,
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> Response:
    """Download one checker case's reference output, read under the problem lock."""
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    _require_checker(problem)
    try:
        pinned = await open_case_reference_file(
            ctx.session,
            domain="contest",
            problem_id=problem_id,
            test_case_id=tc_id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=contest_access_recheck(ctx.session, ctx.contest, ctx.actor, require_judging_editor=True),
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc
    return pinned_file_response(pinned)


@router.post(_REFERENCE_PATH, name="problem_judgment_reference_upload")
async def problem_judgment_reference_upload(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    reference_file: UploadFile = File(..., alias=REFERENCE_UPLOAD_FIELD),
    return_to: str = Form("list"),
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> RedirectResponse:
    """Upload or replace one checker case's reference output."""
    return await _change_reference(request, flash, ctx, problem_id, tc_id, return_to, reference_file)


@router.post(f"{_REFERENCE_PATH}/delete", name="problem_judgment_reference_delete")
async def problem_judgment_reference_delete(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    return_to: str = Form("list"),
    ctx: ContestAdminContext = Depends(get_judging_data_context),
) -> RedirectResponse:
    """Remove one checker case's reference output, leaving its input and sample output in place."""
    return await _change_reference(request, flash, ctx, problem_id, tc_id, return_to, None)
