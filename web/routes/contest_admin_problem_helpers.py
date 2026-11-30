#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import cast

import anyio
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi_flash import FlashCategory, FlashDep

from shared.enumerations import ProblemValidatorType
from shared.services.security_headers import allow_external_images
from shared.services.testcase_text_preview import (
    CheckerRowPreview,
    read_checker_row_preview,
    read_testcase_text_preview,
)
from shared.services.testcase_view import ReferenceCellView, TestCaseRowView
from shared.tc_zip import MAX_INLINE_TESTCASE_BYTES
from web.dependencies import ContestAdminContext
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.services.problem_service import (
    delete_md_statement,
    delete_testcase_files,
    get_problem_in_contest,
    get_statement_path,
    read_testcase_full,
    read_testcase_preview,
    renumber_testcase_files,
    save_md_statement,
    save_problem_statement,
    save_testcase_files,
)

logger = logging.getLogger(__name__)

LanguageLimitForm = dict[str, str | int]


# ---------------------------------------------------------------------------
# anyio thread-run closure factories
# ---------------------------------------------------------------------------


def _run_sync0[T](fn: Callable[[], T]) -> Callable[[], T]:
    return fn


def _save_problem_statement_for(problem_id: str, pdf_bytes: bytes, statement_dir: Path) -> Callable[[], None]:
    def _save() -> None:
        save_problem_statement(problem_id, pdf_bytes, statement_dir)

    return _save


def _save_md_statement_for(problem_id: str, md_text: str, statement_dir: Path) -> Callable[[], None]:
    def _save() -> None:
        save_md_statement(problem_id, md_text, statement_dir)

    return _save


def _delete_md_statement_for(problem_id: str, statement_dir: Path) -> Callable[[], None]:
    def _delete() -> None:
        delete_md_statement(problem_id, statement_dir)

    return _delete


def _delete_pdf_statement_for(problem_id: str, statement_dir: Path) -> Callable[[], None]:
    def _delete() -> None:
        get_statement_path(problem_id, statement_dir).unlink(missing_ok=True)

    return _delete


def _save_testcase_files_for(
    problem_id: str,
    ordinal: int,
    in_bytes: bytes,
    out_bytes: bytes | None,
    testcase_dir: Path,
) -> Callable[[], tuple[int, int | None]]:
    def _save() -> tuple[int, int | None]:
        return save_testcase_files(problem_id, ordinal, in_bytes, out_bytes, testcase_dir)

    return _save


def _delete_testcase_files_for(problem_id: str, ordinal: int, testcase_dir: Path) -> Callable[[], None]:
    def _delete() -> None:
        delete_testcase_files(problem_id, ordinal, testcase_dir)

    return _delete


def _renumber_testcase_files_for(
    problem_id: str,
    old_ordinal: int,
    new_ordinal: int,
    testcase_dir: Path,
) -> Callable[[], None]:
    def _renumber() -> None:
        renumber_testcase_files(problem_id, old_ordinal, new_ordinal, testcase_dir)

    return _renumber


def _read_testcase_preview_for(problem_id: str, ordinal: int, testcase_dir: Path) -> Callable[[], tuple[str, str]]:
    def _read() -> tuple[str, str]:
        return read_testcase_preview(problem_id, ordinal, testcase_dir)

    return _read


def _read_testcase_full_for(problem_id: str, ordinal: int, testcase_dir: Path) -> Callable[[], tuple[str, str]]:
    def _read() -> tuple[str, str]:
        return read_testcase_full(problem_id, ordinal, testcase_dir)

    return _read


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def _html(response: object) -> HTMLResponse:
    return cast(HTMLResponse, response)


def _editor_html(response: object) -> HTMLResponse:
    """Cast an editor-page response and let its document load external editorial images."""
    return allow_external_images(_html(response))


def _redirect(url: str, status_code: int = 303) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status_code)


# ---------------------------------------------------------------------------
# Contest-state helpers
# ---------------------------------------------------------------------------


def _is_edit_allowed(contest: Contest) -> bool:
    return contest.upcoming and contest.active


def _is_limits_edit_allowed(contest: Contest) -> bool:
    return contest.active and not contest.is_past


def _is_remove_allowed(contest: Contest) -> bool:
    return contest.upcoming and contest.active


def _remove_blocked_reason(contest: Contest) -> str | None:
    if _is_remove_allowed(contest):
        return None
    if contest.is_running:
        return "Contest is running — wait until it ends"
    if contest.is_past:
        return "Contest has ended"
    if not contest.active:
        return "Contest is inactive"
    return "Removal not allowed"


async def _editable_problem(
    ctx: ContestAdminContext,
    problem_id: str,
    flash: FlashDep,
) -> Problem | None:
    """Load the problem and refuse every reason it may not be edited.

    Returns:
        The problem, or ``None`` when a flash has been set and the caller should
        redirect: the contest is not editable or the problem is gone.
    """
    problem = await get_problem_in_contest(ctx.session, ctx.contest, problem_id)
    if problem is None:
        flash("Problem not found.", FlashCategory.DANGER)
        return None
    return problem


async def load_checker_row_previews(
    problem_id: str,
    test_cases: list[ProblemTestCase],
    testcase_dir: Path,
) -> dict[str, CheckerRowPreview]:
    """Read every checker row's input prefix and reference state, in one thread trip.

    Args:
        problem_id: The output-checker problem.
        test_cases: Its cases.
        testcase_dir: The Contest test-case root.

    Returns:
        dict[str, CheckerRowPreview]: Keyed by test-case id.
    """
    ordinals = [(tc.id, tc.ordinal, tc.is_sample) for tc in test_cases]

    def _read() -> dict[str, CheckerRowPreview]:
        return {
            tc_id: read_checker_row_preview(problem_id, ordinal, testcase_dir, is_sample=is_sample)
            for tc_id, ordinal, is_sample in ordinals
        }

    return await anyio.to_thread.run_sync(_read)


async def load_testcase_row_previews(
    problem: Problem,
    testcase_dir: Path,
) -> tuple[dict[str, tuple[str, str]], dict[str, CheckerRowPreview] | None]:
    """Read what every list row of ``problem`` previews.

    A standard or interactive problem keeps its existing previews. An output
    checker reads bounded, boundary-safe prefixes instead, plus each reference's
    observed presence and size; it never reads a whole reference file.

    Args:
        problem: The problem, with its cases loaded.
        testcase_dir: The Contest test-case root.

    Returns:
        tuple: The standard previews (empty for a checker) and the checker
        previews (``None`` for every other strategy), both keyed by case id.
    """
    cases = list(problem.test_cases)
    if problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER:
        return {}, await load_checker_row_previews(problem.id, cases, testcase_dir)
    previews: dict[str, tuple[str, str]] = {}
    for tc in cases:
        previews[tc.id] = await anyio.to_thread.run_sync(
            _read_testcase_preview_for(problem.id, tc.ordinal, testcase_dir)
        )
    return previews, None


def _reference_cell(request: Request, slug: str, tc: ProblemTestCase, preview: CheckerRowPreview) -> ReferenceCellView:
    """Build a checker row's reference cell and its owner action URLs."""
    params = {"slug": slug, "problem_id": tc.problem_id, "tc_id": tc.id}
    return ReferenceCellView(
        preview=preview.reference,
        download_url=str(request.url_for("problem_judgment_reference_download", **params)),
        upload_url=str(request.url_for("problem_judgment_reference_upload", **params)),
        delete_url=str(request.url_for("problem_judgment_reference_delete", **params)),
    )


async def reference_panel_context(
    request: Request,
    contest: Contest,
    problem_id: str,
    tc: ProblemTestCase,
    testcase_dir: Path,
) -> dict[str, object]:
    """Return the edit page's reference-output panel context for a checker case.

    The preview is a bounded, unlocked page read observed on the file; the
    download link goes through the locked owner download.

    Args:
        request: The current request, for URL building.
        contest: The contest that owns the problem.
        problem_id: The output-checker problem.
        tc: The case being edited.
        testcase_dir: The Contest test-case root.

    Returns:
        dict[str, object]: ``reference`` plus the download, upload and delete URLs.
    """
    preview = await anyio.to_thread.run_sync(read_testcase_text_preview, problem_id, tc.ordinal, "ref", testcase_dir)
    params = {"slug": contest.login_slug, "problem_id": problem_id, "tc_id": tc.id}
    return {
        "reference": preview,
        "reference_download_url": str(request.url_for("problem_judgment_reference_download", **params)),
        "reference_upload_url": str(request.url_for("problem_judgment_reference_upload", **params)),
        "reference_delete_url": str(request.url_for("problem_judgment_reference_delete", **params)),
    }


def build_testcase_row_views(
    request: Request,
    contest: Contest,
    test_cases: list[ProblemTestCase],
    previews: dict[str, tuple[str, str]],
    checker_previews: dict[str, CheckerRowPreview] | None = None,
) -> list[TestCaseRowView]:
    """Adapt Web ``ProblemTestCase`` rows into shared list-partial view models.

    URLs are pre-built with the slug-scoped Web route names so the shared
    template never resolves module-specific ``url_for`` names.

    Args:
        request: The current request, for URL building.
        contest: The contest that owns the problem.
        test_cases: The problem's cases.
        previews: Standard ``(input, output)`` previews keyed by case id.
        checker_previews: For an output-checker problem, each row's input prefix
            and reference state (:func:`load_checker_row_previews`); the row then
            carries a reference cell. ``None`` for every other strategy.

    Returns:
        list[TestCaseRowView]: The rows, in ordinal order.
    """
    slug = contest.login_slug
    rows: list[TestCaseRowView] = []
    for tc in sorted(test_cases, key=lambda item: item.ordinal):
        in_size = tc.input_size_bytes or 0
        out_size = tc.output_size_bytes or 0
        in_preview, out_preview = previews.get(tc.id, ("", ""))
        reference = None
        if checker_previews is not None and (checker_preview := checker_previews.get(tc.id)) is not None:
            in_preview, out_preview = checker_preview.input_preview, checker_preview.output.text
            reference = _reference_cell(request, slug, tc, checker_preview)
        rows.append(
            TestCaseRowView(
                id=tc.id,
                ordinal=tc.ordinal,
                is_sample=tc.is_sample,
                has_explanation=bool(tc.explanation),
                input_preview=in_preview,
                output_preview=out_preview,
                input_size_bytes=in_size,
                output_size_bytes=out_size,
                is_large=in_size > MAX_INLINE_TESTCASE_BYTES or out_size > MAX_INLINE_TESTCASE_BYTES,
                edit_url=str(request.url_for("edit_test_case_form", slug=slug, problem_id=tc.problem_id, tc_id=tc.id)),
                download_url=str(
                    request.url_for("download_test_case", slug=slug, problem_id=tc.problem_id, tc_id=tc.id)
                ),
                replace_url=str(
                    request.url_for("problem_judgment_case_replace", slug=slug, problem_id=tc.problem_id, tc_id=tc.id)
                ),
                delete_url=str(
                    request.url_for("problem_judgment_case_delete", slug=slug, problem_id=tc.problem_id, tc_id=tc.id)
                ),
                move_url=str(request.url_for("move_test_case_route", slug=slug, problem_id=tc.problem_id, tc_id=tc.id)),
                toggle_sample_url=str(
                    request.url_for(
                        "problem_judgment_case_toggle_sample", slug=slug, problem_id=tc.problem_id, tc_id=tc.id
                    )
                ),
                reference=reference,
            )
        )
    return rows


@lru_cache(maxsize=128)
def _label(ordinal: int) -> str:
    """Bijective base-26: 1→A, 2→B, ..., 26→Z, 27→AA"""
    result = ""
    n = ordinal
    while n > 0:
        n, remainder = divmod(n - 1, 26)
        result = chr(ord("A") + remainder) + result
    return result
