#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Contest editor's dedicated per-test-case page.

One form: the page for editing one existing case, which is also the offline
round-trip's landing place for a case too large to edit inline. The page for
typing a *new* case retired with the split -- new cases are typed as rows on the
judgment-data test-cases page and saved there.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from shared.enumerations import ProblemValidatorType, RoleEnum
from shared.services.editor_urls import editor_url
from shared.services.locked_testcase_edit import load_locked_testcase_edit_data
from shared.services.locked_testcase_reads import (
    Recheck,
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    read_unavailable_error,
)
from shared.services.problem_package.testcase_output_policy import output_policy_for
from web.config import settings
from web.dependencies import ContestAdminContext, ContestContext, get_contest_context
from web.routes.contest_admin_problem_helpers import _html
from web.routes.contest_judging_fix import editor_fix_allowed, judging_fix_form, may_edit_judging_data
from web.routes.contest_problem_access import current_contest_role, refresh_contest_state
from web.services.problem_service import get_problem_in_contest

router = APIRouter(prefix="/c/{slug}/admin/problems", tags=["contest_admin_problems"])


def _may_view_test_case(ctx: ContestAdminContext | ContestContext, role: RoleEnum | None) -> bool:
    """Allow admins to view inactive contests and eligible chief judges to view active ones."""
    return role in (RoleEnum.UBERADMIN, RoleEnum.ADMIN) or may_edit_judging_data(ctx.contest, ctx.actor, role)


def _recheck_admin_view(ctx: ContestAdminContext) -> Recheck:
    """Recheck the current actor's access to the test case under the lock."""

    async def _recheck() -> None:
        await refresh_contest_state(ctx.session, ctx.contest)
        role = await current_contest_role(ctx.session, ctx.contest, ctx.actor)
        if not _may_view_test_case(ctx, role):
            raise HTTPException(status_code=403)

    return _recheck


@router.get("/{problem_id}/test-cases/{tc_id}/edit", response_class=HTMLResponse, name="edit_test_case_form")
async def edit_test_case_form(
    request: Request,
    problem_id: str,
    tc_id: str,
    ctx: Annotated[ContestContext, Depends(get_contest_context)],
) -> HTMLResponse:
    """Render the test-case editor for an administrator or eligible chief judge."""
    if not _may_view_test_case(ctx, ctx.actor.role):
        raise HTTPException(status_code=403)
    return await render_test_case_form(
        request, problem_id, tc_id, ContestAdminContext(ctx.contest, ctx.session, ctx.actor)
    )


async def render_test_case_form(
    request: Request,
    problem_id: str,
    tc_id: str,
    ctx: ContestAdminContext,
    *,
    submitted: dict[str, str | bool] | None = None,
    errors: list[str] | None = None,
) -> HTMLResponse:
    """Render the existing case or echo a rejected form without changing it."""
    templates = request.app.state.templates
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        raise HTTPException(status_code=404, detail="Problem not found")

    try:
        locked = await load_locked_testcase_edit_data(
            ctx.session,
            domain="contest",
            problem_id=problem.id,
            tc_id=tc_id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            load_inline_content=submitted is None,
            recheck=_recheck_admin_view(ctx),
        )
    except TestCaseNotPublic as exc:
        raise HTTPException(status_code=404, detail="Test case not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc

    reference_panel: dict[str, object] = {}
    if locked.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        params = {"slug": ctx.contest.login_slug, "problem_id": problem.id, "tc_id": locked.id}
        reference_panel = {
            "reference": locked.reference_preview,
            "reference_download_url": str(request.url_for("problem_judgment_reference_download", **params)),
            "reference_upload_url": str(request.url_for("problem_judgment_reference_upload", **params)),
            "reference_delete_url": str(request.url_for("problem_judgment_reference_delete", **params)),
        }

    return _html(
        templates.TemplateResponse(
            request,
            "admin/problems/testcase_edit.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "problem": problem,
                "tc": locked,
                "interactive": locked.validator_type is ProblemValidatorType.INTERACTIVE,
                "output_policy": output_policy_for(locked.validator_type).value,
                "offline": locked.offline,
                "input_size_bytes": locked.input_size_bytes,
                "output_size_bytes": locked.output_size_bytes,
                "download_url": str(
                    request.url_for(
                        "download_test_case", slug=ctx.contest.login_slug, problem_id=problem.id, tc_id=locked.id
                    )
                ),
                "replace_url": str(
                    request.url_for(
                        "replace_test_case", slug=ctx.contest.login_slug, problem_id=problem.id, tc_id=locked.id
                    )
                ),
                "form_data": submitted
                if submitted is not None
                else {
                    "tc_in": locked.input_content,
                    "tc_out": locked.output_content,
                    "is_sample": locked.is_sample,
                    "explanation": locked.explanation or "",
                },
                "errors": errors or [],
                "is_edit_allowed": editor_fix_allowed(ctx),
                "judging_fix": await judging_fix_form(ctx, problem),
                "back_url": editor_url(
                    request.url_for(
                        "problem_judgment_cases",
                        slug=ctx.contest.login_slug,
                        problem_id=problem.id,
                    ).path,
                    anchor=f"tc-{locked.id}",
                ),
                **reference_panel,
            },
            status_code=422 if errors else 200,
        )
    )
