#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Managing one output-checker case's reference output on its own.

Download, upload/replace and remove the ``.out`` of one checker case without
touching its input, sample flag or explanation. Before these routes, the only way
to change a reference was to replace the whole case from a ZIP.

Every change goes through :func:`arena.services.admin_problem_case_actions.apply_case_action`
like any other case action: the staged swap, the edit journal, the generation
bump and auto-disable all apply. Nothing is rejudged automatically; the
judgment-data page keeps showing its "Rejudge all" prompt (issue #14).

Guards mirror the sibling case routes: a problem editor, and ownership unless the
caller is an administrator. Every route answers ``404`` for a problem that is
not an output checker or a case of another problem.

Each route checks ownership and the strategy again once it holds the problem
lock, from fresh rows: a request can queue behind an editor action for a while,
and an account transfer or a strategy change committed meanwhile must win.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.database import get_db
from arena.dependencies.admin import require_arena_problem_editor
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.routes.admin_problem_common import flash_auto_disabled, get_problem_or_403
from arena.routes.admin_problem_judgment_urls import judgment_page_url
from arena.services import admin_problem_tc_service
from arena.services.admin_problem_case_actions import ProblemVanished, apply_case_action
from arena.services.problem_access_service import current_actor_privileges
from shared.db_schema import arena_test_cases
from shared.enumerations import ProblemValidatorType
from shared.services.editor_urls import editor_url
from shared.services.locked_testcase_reads import (
    Recheck,
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    open_case_reference_file,
    read_unavailable_error,
)
from shared.services.pinned_file import pinned_file_response
from shared.services.testcase_pending_ops import PendingTestCaseOps, reference_change_content
from shared.services.testcase_reference_upload import REFERENCE_UPLOAD_FIELD, read_reference_upload

router = APIRouter(prefix="/admin", tags=["arena-admin-problems"])

_REFERENCE_PATH = "/problems/{problem_id}/judgment/test-cases/{tc_id}/reference"


async def _checker_problem(problem_id: str, current_user: ArenaUser, session: AsyncSession) -> ArenaProblem:
    """Resolve an output-checker problem the caller may edit.

    Raises:
        HTTPException: ``404`` for a problem the caller may not edit, or one that
            is not an output checker.
    """
    problem = await get_problem_or_403(problem_id, current_user, session)
    if problem.validator_type is not ProblemValidatorType.OUTPUT_CHECKER:
        raise HTTPException(status_code=404, detail="Not found")
    return problem


class _AccessLost(Exception):
    """The caller lost the right to change this problem while waiting for its lock."""


def recheck_problem_owner(session: AsyncSession, problem: ArenaProblem, current_user: ArenaUser) -> Recheck:
    """Return the strategy-agnostic under-lock check that the caller may still edit ``problem``.

    Re-reads the caller's role and ``can_edit`` from the database and refreshes
    the problem's ``owner_id``, so a demotion or ownership transfer committed
    during the lock wait wins.

    Args:
        session: Active async database session.
        problem: Problem row being accessed.
        current_user: Authenticated editor.

    Returns:
        Recheck: Async callable raising :class:`_AccessLost` when access was revoked.
    """
    user_id = current_user.id

    async def _recheck() -> None:
        privileges = await current_actor_privileges(session, user_id)
        if privileges is None or not privileges.may_edit_problems:
            raise _AccessLost("You can no longer edit problems.")
        await session.refresh(problem, attribute_names=["owner_id", "validator_type"])
        if not privileges.is_admin and problem.owner_id != user_id:
            raise _AccessLost("You no longer own this problem.")

    return _recheck


def _recheck_owner(session: AsyncSession, problem: ArenaProblem, current_user: ArenaUser) -> Recheck:
    """Return the under-lock check that the caller may still change a checker problem.

    Delegates account and ownership checks to :func:`recheck_problem_owner` and
    explicitly retains the under-lock ``OUTPUT_CHECKER`` strategy check for
    reference upload, delete, and download mutations.
    """
    owner_check = recheck_problem_owner(session, problem, current_user)

    async def _recheck() -> None:
        await owner_check()
        if problem.validator_type is not ProblemValidatorType.OUTPUT_CHECKER:
            raise _AccessLost("This problem no longer uses an output checker.")

    return _recheck


def _back(request: Request, problem_id: str, tc_id: str, return_to: str) -> RedirectResponse:
    """Redirect to the case's edit page, or to its row on the test-cases page."""
    if return_to == "edit":
        url = str(request.url_for("arena_admin_problem_tc_edit", problem_id=problem_id, tc_id=tc_id))
        return RedirectResponse(url=url, status_code=303)
    return RedirectResponse(
        url=editor_url(judgment_page_url(request, problem_id), anchor=f"tc-{tc_id}"), status_code=303
    )


async def _change_reference(
    request: Request,
    flash: FlashDep,
    session: AsyncSession,
    problem: ArenaProblem,
    current_user: ArenaUser,
    tc_id: str,
    return_to: str,
    upload: UploadFile | None,
) -> Response:
    """Set (``upload``) or remove (``None``) one case's reference output."""
    problem_id = problem.id
    test_case = await admin_problem_tc_service.get_testcase(session, tc_id, problem_id=problem_id)
    if test_case is None:
        raise HTTPException(status_code=404, detail="Test case not found")
    ordinal = test_case.ordinal
    try:
        output_bytes = await read_reference_upload(upload) if upload is not None else None
        outcome = await apply_case_action(
            session,
            problem,
            PendingTestCaseOps(replacements={tc_id: reference_change_content(output_bytes)}),
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=_recheck_owner(session, problem, current_user),
        )
        flash_auto_disabled(flash, problem, outcome.disabled_reason)
    except ProblemVanished:
        flash("Problem not found.", FlashCategory.DANGER)
        return _back(request, problem_id, tc_id, return_to)
    except (ValueError, _AccessLost) as exc:
        flash(str(exc), FlashCategory.DANGER)
        return _back(request, problem_id, tc_id, return_to)
    verb = "saved" if upload is not None else "removed"
    # A reorder committed while this request waited may have moved the case: name
    # it by the ordinal it has now, not the one loaded before the lock.
    current = await session.scalar(select(arena_test_cases.c.ordinal).where(arena_test_cases.c.id == tc_id))
    flash(f"Reference output of test case #{current or ordinal} {verb}.", FlashCategory.SUCCESS)
    return _back(request, problem_id, tc_id, return_to)


@router.get(_REFERENCE_PATH, name="arena_admin_problem_judgment_reference_download")
async def admin_problem_judgment_reference_download(
    problem_id: str,
    tc_id: str,
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download one checker case's reference output, read under the problem lock."""
    problem = await _checker_problem(problem_id, current_user, session)
    try:
        pinned = await open_case_reference_file(
            session,
            domain="arena",
            problem_id=problem.id,
            test_case_id=tc_id,
            testcase_dir=settings.PROBLEM_TESTCASE_DIR,
            recheck=_recheck_owner(session, problem, current_user),
        )
    except (TestCaseNotPublic, _AccessLost) as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc
    return pinned_file_response(pinned)


@router.post(_REFERENCE_PATH, name="arena_admin_problem_judgment_reference_upload")
async def admin_problem_judgment_reference_upload(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    reference_file: UploadFile = File(..., alias=REFERENCE_UPLOAD_FIELD),
    return_to: str = Form("list"),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Upload or replace one checker case's reference output."""
    problem = await _checker_problem(problem_id, current_user, session)
    return await _change_reference(request, flash, session, problem, current_user, tc_id, return_to, reference_file)


@router.post(f"{_REFERENCE_PATH}/delete", name="arena_admin_problem_judgment_reference_delete")
async def admin_problem_judgment_reference_delete(
    request: Request,
    problem_id: str,
    tc_id: str,
    flash: FlashDep,
    return_to: str = Form("list"),
    current_user: ArenaUser = Depends(require_arena_problem_editor),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Remove one checker case's reference output, leaving its input and sample output in place."""
    problem = await _checker_problem(problem_id, current_user, session)
    return await _change_reference(request, flash, session, problem, current_user, tc_id, return_to, None)
