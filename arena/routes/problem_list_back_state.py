#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""URL builders for the public problem list's back-state.

A problem's detail page remembers the list it was opened from as ``back_*`` query
parameters. The prev/next arrows forward them to the neighbouring problem, and
"Back to list" turns them back into the list's own filter parameters. Both
directions live here so a filter added to the list is threaded through one place.
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import Request

from arena.services import problem_browse_service


def problem_detail_url(
    request: Request,
    *,
    arena_number: int,
    back_page: str,
    back_search: str,
    back_sort_by: str,
    back_category_slugs: list[str],
    back_language: str = "",
    back_collection_slug: str = "",
    back_judge_type: str = "",
    back_source: str = "",
    collection_path: bool = False,
) -> str:
    """Build a problem detail URL preserving back-state query params.

    Args:
        request: Current HTTP request.
        arena_number: Target problem's public arena number.
        back_page: Page number to restore when returning to the list.
        back_search: Search query to restore.
        back_sort_by: Sort key to restore.
        back_category_slugs: Category filter slugs to restore.
        back_language: Statement-language filter to restore.
        back_collection_slug: Collection scope to restore. Scalar, so unlike the
            category slugs it needs no ``doseq`` pass of its own.
        back_judge_type: Judge-type filter to restore. Without it the second arrow
            click would walk out of a judge-type-filtered list.
        back_source: Exact-source filter to restore, for the same reason.

        collection_path: Use the validated path collection instead of legacy query scope.

    Returns:
        str: URL for the problem detail page with back-state params attached.
    """
    params: dict[str, str] = {}
    if back_page and back_page != "1":
        params["back_page"] = back_page
    if back_search:
        params["back_search"] = back_search
    if back_language:
        params["back_language"] = back_language
    if back_judge_type:
        params["back_judge_type"] = back_judge_type
    if back_source:
        params["back_source"] = back_source
    if back_sort_by and (back_search.strip() or back_sort_by != problem_browse_service.DEFAULT_SORT):
        params["back_sort_by"] = back_sort_by
    if back_collection_slug and not collection_path:
        params["back_collection_slug"] = back_collection_slug
    base_url = (
        str(request.url_for("arena_collection_problem_detail", slug=back_collection_slug, arena_number=arena_number))
        if collection_path
        else str(request.url_for("arena_problem_detail", arena_number=arena_number))
    )
    qs = urlencode(params)
    cat_qs = urlencode({"back_category_slugs": back_category_slugs}, doseq=True)
    query_parts = [p for p in (qs, cat_qs) if p]
    return f"{base_url}?{'&'.join(query_parts)}" if query_parts else base_url


def problem_list_back_url(
    request: Request,
    *,
    back_page: str,
    back_search: str,
    back_sort_by: str,
    back_category_slugs: list[str],
    back_language: str = "",
    back_collection_slug: str = "",
    back_judge_type: str = "",
    back_source: str = "",
    collection_path: bool = False,
) -> str:
    """Reconstruct the problem list URL from the back-state query params.

    Args:
        request: Current HTTP request (used to resolve the list route URL).
        back_page: Page number to return to.
        back_search: Search query to restore.
        back_sort_by: Sort key to restore.
        back_category_slugs: Category filter slugs to restore.
        back_language: Statement-language filter to restore.
        back_collection_slug: Collection scope to restore.
        back_judge_type: Judge-type filter to restore, as ``?judge_type=``.
        back_source: Exact-source filter to restore, as ``?source=``.

        collection_path: Use the validated path collection instead of legacy query scope.

    Returns:
        str: Fully-qualified URL for the problem list with state restored.
    """
    params: dict[str, str] = {}
    if back_page and back_page != "1":
        params["page"] = back_page
    if back_search:
        params["search"] = back_search
    if back_language:
        params["language"] = back_language
    if back_judge_type:
        params["judge_type"] = back_judge_type
    if back_source:
        params["source"] = back_source
    if back_sort_by and (back_search.strip() or back_sort_by != problem_browse_service.DEFAULT_SORT):
        params["sort_by"] = back_sort_by
    if back_collection_slug and not collection_path:
        params["collection"] = back_collection_slug
    base_url = (
        str(request.url_for("arena_collection_problem_list", slug=back_collection_slug))
        if collection_path
        else str(request.url_for("arena_problem_list"))
    )
    qs = urlencode(params)
    cat_qs = urlencode({"category_slugs": back_category_slugs}, doseq=True)
    query_parts = [p for p in (qs, cat_qs) if p]
    return f"{base_url}?{'&'.join(query_parts)}" if query_parts else base_url
