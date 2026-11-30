#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Test-case view models for the Arena judgment-data pages.

The list rows are shared by the test-cases page and the reorder fragment, which
must render identical rows -- including an output checker's reference cell and
its actions -- so a drag-reorder never drops a control. The edit page's
reference panel is built here too, beside the cells that link to the same
reference routes.
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import Request

from arena.config import settings
from arena.models.arena_problems import ArenaProblem, ArenaTestCase
from arena.routes.admin_problem_judgment_urls import with_query
from arena.services.admin_problem_tc_service import TestCaseView
from shared.services.testcase_text_preview import read_testcase_text_preview
from shared.services.testcase_view import ReferenceCellView, TestCaseRowView


def build_testcase_row_views(
    request: Request,
    problem_id: str,
    views: list[TestCaseView],
) -> list[TestCaseRowView]:
    """Adapt Arena ``TestCaseView`` items into shared list-partial view models.

    URLs are pre-built with the Arena route names so the shared template never
    resolves module-specific ``url_for`` names. The current request's query
    string -- the problem list's page, filters, and sort -- rides along on every
    row action so a save or delete that redirects back to this page does not
    lose it either. An output-checker row also gets its reference-output cell
    and the owner's reference actions.

    Args:
        request: The current request, for URL building.
        problem_id: The problem whose rows are built.
        views: The service's per-case views.

    Returns:
        list[TestCaseRowView]: The rows, in the given order.
    """
    query = request.url.query
    rows: list[TestCaseRowView] = []
    for tc in views:
        reference = None
        if tc.reference is not None:
            reference = ReferenceCellView(
                preview=tc.reference,
                download_url=str(
                    request.url_for(
                        "arena_admin_problem_judgment_reference_download", problem_id=problem_id, tc_id=tc.id
                    )
                ),
                upload_url=with_query(
                    str(
                        request.url_for(
                            "arena_admin_problem_judgment_reference_upload", problem_id=problem_id, tc_id=tc.id
                        )
                    ),
                    query,
                ),
                delete_url=with_query(
                    str(
                        request.url_for(
                            "arena_admin_problem_judgment_reference_delete", problem_id=problem_id, tc_id=tc.id
                        )
                    ),
                    query,
                ),
            )
        rows.append(
            TestCaseRowView(
                id=tc.id,
                ordinal=tc.ordinal,
                is_sample=tc.is_sample,
                has_explanation=tc.has_explanation,
                input_preview=tc.input_preview,
                output_preview=tc.output_preview,
                input_size_bytes=tc.input_size_bytes,
                output_size_bytes=tc.output_size_bytes,
                is_large=tc.is_large,
                edit_url=with_query(
                    str(request.url_for("arena_admin_problem_tc_edit", problem_id=problem_id, tc_id=tc.id)), query
                ),
                download_url=str(
                    request.url_for("arena_admin_problem_tc_download", problem_id=problem_id, tc_id=tc.id)
                ),
                replace_url=with_query(
                    str(
                        request.url_for("arena_admin_problem_judgment_case_replace", problem_id=problem_id, tc_id=tc.id)
                    ),
                    query,
                ),
                move_url=with_query(
                    str(request.url_for("arena_admin_problem_tc_move", problem_id=problem_id, tc_id=tc.id)), query
                ),
                toggle_sample_url=with_query(
                    str(
                        request.url_for(
                            "arena_admin_problem_judgment_case_toggle_sample", problem_id=problem_id, tc_id=tc.id
                        )
                    ),
                    query,
                ),
                delete_url=with_query(
                    str(
                        request.url_for("arena_admin_problem_judgment_case_delete", problem_id=problem_id, tc_id=tc.id)
                    ),
                    query,
                ),
                reference=reference,
            )
        )
    return rows


def reference_panel_urls(request: Request, problem_id: str, tc_id: str) -> dict[str, str]:
    """Return the owner reference action URLs for one checker test case."""
    names = {
        "reference_download_url": "arena_admin_problem_judgment_reference_download",
        "reference_upload_url": "arena_admin_problem_judgment_reference_upload",
        "reference_delete_url": "arena_admin_problem_judgment_reference_delete",
    }
    return {key: str(request.url_for(name, problem_id=problem_id, tc_id=tc_id)) for key, name in names.items()}


async def reference_panel_context(request: Request, problem: ArenaProblem, tc: ArenaTestCase) -> dict[str, Any]:
    """Return the edit page's reference-output panel context for a checker case.

    The preview is a bounded, unlocked page read observed on the file; the
    download link goes through the locked owner download.

    Args:
        request: The current request, for URL building.
        problem: The output-checker problem.
        tc: The case being edited.

    Returns:
        dict[str, Any]: ``reference`` plus the download, upload and delete URLs.
    """
    preview = await anyio.to_thread.run_sync(
        read_testcase_text_preview, problem.id, tc.ordinal, "ref", settings.PROBLEM_TESTCASE_DIR
    )
    return {"reference": preview, **reference_panel_urls(request, problem.id, tc.id)}
