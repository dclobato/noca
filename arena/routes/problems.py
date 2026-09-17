#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem browsing routes for the Arena platform.

Only ``GET /problems`` (the list) is public; it keeps the optional
``current_user`` dependency, following the same pattern used in
``arena/routes/root.py`` and ``arena/routes/help.py``.  Every other route here
(problem detail and its sub-resources, submit, favorite, request-removal)
requires a logged-in user via ``require_arena_user``.

Routes:
  GET  /problems                                        arena_problem_list
  GET  /problems/{arena_number}                         arena_problem_detail
  GET  /problems/{arena_number}/print                   arena_problem_print
  GET  /problems/{arena_number}/rating-history          arena_problem_rating_history_public
  GET  /problems/{arena_number}/statistics              arena_problem_statistics
  GET  /problems/{arena_number}/statistics.json         arena_problem_statistics_data
  GET  /problems/{arena_number}/sample-testcases.zip    arena_problem_sample_testcases_zip
  GET  /problems/{arena_number}/export                  arena_problem_export
  POST /problems/{arena_number}/submit                  arena_problem_submit
  POST /problems/{arena_number}/favorite                arena_problem_toggle_favorite
  POST /problems/{arena_number}/request-removal         arena_problem_request_removal
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

import anyio
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi_flash import FlashCategory, FlashDep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from arena.config import settings
from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user, require_arena_user
from arena.dependencies.problem_export_rate_limit import arena_problem_export_rate_limit
from arena.dependencies.user_read_rate_limit import arena_user_read_rate_limit
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import (
    admin_collection_service,
    admin_problem_interaction_service,
    admin_problem_io_service,
    arena_favorite_service,
    arena_problem_assignment_service,
    problem_browse_service,
    problem_stats_service,
    problem_tc_export_service,
)
from arena.services.arena_problem_set_service import (
    AcceptingSetInfo,
    problem_accepting_set_for_user,
)
from arena.services.pagination_service import parse_page
from arena.services.problem_access_service import accepts_free_practice
from arena.services.statement_language_service import safe_statement_language
from arena.services.submission_service import (
    ArenaSubmissionRateLimitError,
    ArenaSubmissionServiceError,
    create_arena_submission,
)
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema import languages as languages_table
from shared.db_schema.arena import arena_submissions
from shared.enumerations import (
    ArenaEditorialReleasePolicy,
    ArenaNotificationKind,
    ArenaRole,
    Environment,
    ProblemValidatorType,
    StatementLanguage,
)
from shared.http_params import DbId
from shared.language_registry import ace_mode_for_language_id, default_stub_for_language_id
from shared.services.arena_difficulty_display import difficulty_display
from shared.services.arena_notification_service import create_arena_notification
from shared.services.problem_export_cache import SAMPLE_CASES_SUFFIX, ensure_cached_export, export_cache_dir
from shared.services.problem_package import PackageError
from shared.services.problem_package.upload import safe_package_filename, temporary_package_path
from shared.services.testcase_files import read_testcase_full
from shared.services.valkey_service.queue_ops import enqueue_arena_submission_job

logger = logging.getLogger(__name__)

#: Answered when production has no export cache configured. Arena refuses to
#: start in that state, so this is the guard for a configuration that changed
#: under a running process rather than the expected path.
UNCACHED_IN_PRODUCTION_DETAIL = "Problem export cache is not configured."

router = APIRouter(tags=["arena-problems"], dependencies=[Depends(arena_user_read_rate_limit)])


async def _accessible_problem(
    session: AsyncSession,
    arena_number: int,
    current_user: ArenaUser,
) -> tuple[ArenaProblem, problem_browse_service.AuthorInfo] | None:
    """Load a public problem or an assignment/history-visible problem."""
    return await problem_browse_service.get_enabled_problem_by_number(
        session,
        arena_number,
        viewer_id=current_user.id,
        viewer_role=current_user.role,
        viewer_can_edit=current_user.can_edit,
    )


def _html(response: Any) -> HTMLResponse:
    """Cast a TemplateResponse to HTMLResponse for type-checker satisfaction."""
    return cast(HTMLResponse, response)


def _safe_sort(sort_by: str | None, search: str = "") -> str:
    """Return a validated sort key with relevance as the search default."""
    default_sort = problem_browse_service.RELEVANCE_SORT if search.strip() else problem_browse_service.DEFAULT_SORT
    if sort_by not in problem_browse_service.VALID_SORTS:
        return default_sort
    if sort_by == problem_browse_service.RELEVANCE_SORT and not search.strip():
        return problem_browse_service.DEFAULT_SORT
    return sort_by


def _relative_time(dt: datetime) -> str:
    """Return a human-readable relative time string for *dt* vs. now (UTC).

    Args:
        dt: An aware or naïve datetime to compare against UTC now.

    Returns:
        str: A phrase like "3 days ago" or "just now".
    """
    now = datetime.now(UTC)
    aware_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    delta = now - aware_dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    if seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    if seconds < 7 * 86400:
        d = seconds // 86400
        return f"{d} day{'s' if d != 1 else ''} ago"
    if seconds < 30 * 86400:
        w = seconds // (7 * 86400)
        return f"{w} week{'s' if w != 1 else ''} ago"
    if seconds < 365 * 86400:
        mo = seconds // (30 * 86400)
        return f"{mo} month{'s' if mo != 1 else ''} ago"
    y = seconds // (365 * 86400)
    return f"{y} year{'s' if y != 1 else ''} ago"


def _problem_detail_url(
    request: Request,
    *,
    arena_number: int,
    back_page: str,
    back_search: str,
    back_sort_by: str,
    back_category_slugs: list[str],
    back_language: str = "",
    back_collection_slug: str = "",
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
    if back_sort_by and back_sort_by != problem_browse_service.DEFAULT_SORT:
        params["back_sort_by"] = back_sort_by
    if back_collection_slug:
        params["back_collection_slug"] = back_collection_slug
    base_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))
    qs = urlencode(params)
    cat_qs = urlencode({"back_category_slugs": back_category_slugs}, doseq=True)
    query_parts = [p for p in (qs, cat_qs) if p]
    return f"{base_url}?{'&'.join(query_parts)}" if query_parts else base_url


def _problem_list_back_url(
    request: Request,
    *,
    back_page: str,
    back_search: str,
    back_sort_by: str,
    back_category_slugs: list[str],
    back_language: str = "",
    back_collection_slug: str = "",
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
    if back_sort_by and back_sort_by != problem_browse_service.DEFAULT_SORT:
        params["sort_by"] = back_sort_by
    if back_collection_slug:
        params["collection"] = back_collection_slug
    base_url = str(request.url_for("arena_problem_list"))
    qs = urlencode(params)
    cat_qs = urlencode({"category_slugs": back_category_slugs}, doseq=True)
    query_parts = [p for p in (qs, cat_qs) if p]
    return f"{base_url}?{'&'.join(query_parts)}" if query_parts else base_url


@router.get("/problems", response_class=HTMLResponse, name="arena_problem_list")
async def arena_problem_list(
    request: Request,
    search: str = "",
    sort_by: str | None = None,
    category_slugs: list[str] | None = Query(None),
    collection: str = "",
    language: str = "",
    # Deliberately unbounded here rather than a bounded PageNumber: this public
    # list has always been forgiving about the page (?page=0 shows page one), and
    # parse_page below now caps the value while clamp_page in the service bounds
    # it to the pages that exist, so a hostile page can no longer reach an OFFSET.
    page: int = 1,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the public problem list page.

    Shows all enabled Arena problems in a sortable, searchable, paginated table
    (25 per page).  This is the one Arena content page that remains public; it
    renders for both logged-in users and guests.

    Categories OR together; the collection scope ANDs with them, so
    "InterIF problems about trees or graphs" is expressible.

    Args:
        request: The current HTTP request.
        search: Hybrid search over number, title, statement, source, and author.
        sort_by: Column sort key (relevance while searching; otherwise number_asc).
        category_slugs: Category slugs for OR-based filtering.
        collection: Slug of the collection to scope the list to. A blank value means
            "no scope"; an unknown one is a 404 rather than an empty, unnamed page.
        language: Statement-language filter; an unknown value means "all languages".
        page: 1-based page number.
        current_user: Authenticated ``ArenaUser`` or ``None`` for guests.
        session: Async database session.
    """
    effective_sort = _safe_sort(sort_by, search)
    effective_page = parse_page(page)
    effective_language = safe_statement_language(language)

    # Resolve the scope once, here: the header needs the row anyway, and an
    # unknown slug must 404 rather than render an empty page under no name.
    scoped_collection = await admin_collection_service.get_collection_by_slug(session, collection)
    if collection.strip() and scoped_collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")

    pagination = await problem_browse_service.list_enabled_problems_paginated(
        session,
        page=effective_page,
        per_page=25,
        search=search,
        category_slugs=category_slugs or None,
        collection_id=scoped_collection.id if scoped_collection else None,
        language=effective_language,
        sort_by=effective_sort,
        user_id=current_user.id if current_user else None,
    )
    all_categories = await problem_browse_service.get_all_categories(session)
    all_collections = await problem_browse_service.get_all_collections(session)

    # Build the query-string fragment that detail links carry back to the list,
    # so the "Back to list" button can reconstruct the exact filtered/sorted state.
    back_params: dict[str, str] = {"back_page": str(effective_page), "back_sort_by": effective_sort}
    if search:
        back_params["back_search"] = search
    if effective_language is not None:
        back_params["back_language"] = effective_language.value
    if scoped_collection is not None:
        back_params["back_collection_slug"] = scoped_collection.slug
    back_params_qs = urlencode(back_params)
    if category_slugs:
        back_params_qs += "&" + urlencode({"back_category_slugs": category_slugs}, doseq=True)

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_list.html",
            {
                "current_user": current_user,
                "pagination": pagination,
                "search": search,
                "sort_by": effective_sort,
                "sort_was_explicit": sort_by in problem_browse_service.VALID_SORTS,
                "selected_category_slugs": set(category_slugs or []),
                "all_categories": all_categories,
                "all_collections": all_collections,
                "scoped_collection": scoped_collection,
                "language": effective_language.value if effective_language else "",
                "statement_languages": list(StatementLanguage),
                "page": effective_page,
                "back_params_qs": back_params_qs,
            },
        )
    )


@router.get("/problems/{arena_number:dbid}", response_class=HTMLResponse, name="arena_problem_detail")
async def arena_problem_detail(
    request: Request,
    arena_number: DbId,
    back_page: str = "1",
    back_search: str = "",
    back_sort_by: str = problem_browse_service.DEFAULT_SORT,
    back_category_slugs: list[str] = Query(default=[]),
    back_language: str = "",
    back_collection_slug: str = "",
    continue_submission: str | None = Query(default=None, alias="continue"),
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the problem detail page.

    Shows the problem statement, sample test cases, resource limits, and a
    submission stub panel.  Displays the current user's solve/attempt status
    if logged in.

    When the optional ``continue`` query parameter is provided, the route looks
    up that submission.  If it belongs to the current user and targets the same
    problem, its source code and language are pre-filled in the editor.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        back_page: Page number to restore when returning to the list.
        back_search: Search query to restore.
        back_sort_by: Sort key to restore.
        back_category_slugs: Category filter slugs to restore.
        back_language: Statement-language filter to restore.
        back_collection_slug: Collection scope to restore on the way back.
        continue_submission: Optional submission UUID whose source code should
            pre-fill the editor.  Silently ignored if the submission does not
            belong to the current user or targets a different problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author_info = result

    raw_sample_tcs = sorted([tc for tc in problem.test_cases if tc.is_sample], key=lambda tc: tc.ordinal)
    # PROBLEM_TESTCASE_DIR already resolves to the arena namespace (<root>/arena);
    # do not append ARENA_TC_SUBDIR again or the path becomes <root>/arena/arena.
    tc_dir = settings.PROBLEM_TESTCASE_DIR
    sample_test_cases = []
    for tc in raw_sample_tcs:

        def _read(ordinal: int = tc.ordinal) -> tuple[str, str]:
            return read_testcase_full(problem.id, ordinal, tc_dir)

        in_content, out_content = await anyio.to_thread.run_sync(_read)
        sample_test_cases.append(
            {
                "input_content": in_content,
                "output_content": out_content,
                "explanation": tc.explanation,
                "ordinal": tc.ordinal,
            }
        )

    # An interactive problem's public examples are conversations, not test cases.
    sample_interactions = await admin_problem_interaction_service.list_interactions(session, problem.id)

    lang_result = await session.execute(
        select(languages_table)
        .where(languages_table.c.active == True)  # noqa: E712
        .order_by(languages_table.c.name)
    )
    active_languages = lang_result.mappings().all()
    ace_modes = {row["id"]: ace_mode_for_language_id(row["id"]) for row in active_languages}
    language_stubs = {row["id"]: default_stub_for_language_id(row["id"]) for row in active_languages}

    solved_at: datetime | None = None
    tried_at: datetime | None = None
    relative_solved: str | None = None
    is_favorite: bool = False
    accepting_set: AcceptingSetInfo | None = None
    solved_at, tried_at, is_favorite = await problem_browse_service.get_user_problem_status(
        session, user_id=current_user.id, problem_id=problem.id
    )
    if solved_at is not None:
        relative_solved = _relative_time(solved_at)
    now = datetime.now(UTC)
    accepting_set = await problem_accepting_set_for_user(
        session,
        problem_id=problem.id,
        user_id=current_user.id,
        now=now,
    )
    problem_set_assignments = await arena_problem_assignment_service.get_problem_assignment_overview(
        session,
        actor_id=current_user.id,
        actor_role=current_user.role,
        problem_id=problem.id,
        today=now.date(),
        now=now,
    )
    problem_set_assignment_options = (
        [
            {
                "class_id": group.class_id,
                "problem_sets": [
                    {"set_id": problem_set.set_id, "name": problem_set.name} for problem_set in group.problem_sets
                ],
            }
            for group in problem_set_assignments.eligible
        ]
        if problem_set_assignments is not None
        else []
    )

    # Resolve the optional ?continue=<submission_id> prefill
    prefill_source_code: str | None = None
    prefill_language_id: str | None = None
    if continue_submission:
        sub_row = (
            await session.execute(
                select(
                    arena_submissions.c.source_code,
                    arena_submissions.c.language_id,
                )
                .where(arena_submissions.c.id == continue_submission)
                .where(arena_submissions.c.user_id == current_user.id)
                .where(arena_submissions.c.problem_id == problem.id)
            )
        ).one_or_none()
        if sub_row is not None:
            prefill_source_code = sub_row[0]
            prefill_language_id = sub_row[1]

    back_url = _problem_list_back_url(
        request,
        back_page=back_page,
        back_search=back_search,
        back_sort_by=back_sort_by,
        back_category_slugs=back_category_slugs,
        back_language=back_language,
        back_collection_slug=back_collection_slug,
    )
    rating_history_url = str(request.url_for("arena_problem_rating_history_public", arena_number=arena_number))
    difficulty = difficulty_display(
        problem.rating.rating if problem.rating else None,
        problem.rating.attempted_users if problem.rating else None,
        problem.expected_difficulty,
    )

    show_editorial_link = bool(problem.editorial) and (
        problem.editorial_release_policy is ArenaEditorialReleasePolicy.ALWAYS
        or (problem.editorial_release_policy is ArenaEditorialReleasePolicy.AFTER_AC and solved_at is not None)
    )
    editorial_url = (
        str(request.url_for("arena_problem_editorial_view", arena_number=arena_number)) if show_editorial_link else None
    )
    # Presentation-only hint: the editorial exists but is still gated behind an
    # Accepted verdict.  Mutually exclusive with ``editorial_url`` by construction.
    editorial_pending_ac = (
        bool(problem.editorial)
        and problem.editorial_release_policy is ArenaEditorialReleasePolicy.AFTER_AC
        and solved_at is None
    )

    # The arrows walk the list the reader came from, so they take the same
    # back-state the "Back to list" button does. An unknown collection slug here
    # simply means no scope: a bad back-param must not 404 a valid problem.
    back_collection = await admin_collection_service.get_collection_by_slug(session, back_collection_slug)
    prev_number, next_number = await problem_browse_service.get_adjacent_problem_numbers(
        session,
        arena_number,
        category_slugs=back_category_slugs or None,
        collection_id=back_collection.id if back_collection else None,
        language=safe_statement_language(back_language),
    )
    prev_problem_url: str | None = None
    next_problem_url: str | None = None
    if prev_number is not None:
        prev_problem_url = _problem_detail_url(
            request,
            arena_number=prev_number,
            back_page=back_page,
            back_search=back_search,
            back_sort_by=back_sort_by,
            back_category_slugs=back_category_slugs,
            back_language=back_language,
            back_collection_slug=back_collection_slug,
        )
    if next_number is not None:
        next_problem_url = _problem_detail_url(
            request,
            arena_number=next_number,
            back_page=back_page,
            back_search=back_search,
            back_sort_by=back_sort_by,
            back_category_slugs=back_category_slugs,
            back_language=back_language,
            back_collection_slug=back_collection_slug,
        )

    # A retired or disabled problem keeps serving its existing assignments, so the
    # editor is offered only when create_arena_submission would actually accept it.
    free_practice_open = accepts_free_practice(enabled=problem.enabled, retired_at=problem.retired_at)
    can_submit = free_practice_open or accepting_set is not None

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_detail.html",
            {
                "current_user": current_user,
                "free_practice_open": free_practice_open,
                "can_submit": can_submit,
                "problem": problem,
                "author_info": author_info,
                "sample_test_cases": sample_test_cases,
                "sample_interactions": sample_interactions,
                "active_languages": active_languages,
                "ace_modes": ace_modes,
                "language_stubs": language_stubs,
                "solved_at": solved_at,
                "tried_at": tried_at,
                "relative_solved": relative_solved,
                "is_favorite": is_favorite,
                "back_url": back_url,
                "back_page": back_page,
                "back_search": back_search,
                "back_sort_by": back_sort_by,
                "back_category_slugs": back_category_slugs,
                "back_collection_slug": back_collection_slug,
                "rating_history_url": rating_history_url,
                "difficulty": difficulty,
                "prefill_source_code": prefill_source_code,
                "prefill_language_id": prefill_language_id,
                "accepting_set": accepting_set,
                "problem_set_assignments": problem_set_assignments,
                "problem_set_assignment_options": problem_set_assignment_options,
                "has_custom_validator": problem.validator_type is ProblemValidatorType.INTERACTIVE,
                "editorial_url": editorial_url,
                "editorial_pending_ac": editorial_pending_ac,
                "prev_problem_url": prev_problem_url,
                "next_problem_url": next_problem_url,
                "prev_problem_number": prev_number,
                "next_problem_number": next_number,
            },
        )
    )


@router.get("/problems/{arena_number:dbid}/print", response_class=HTMLResponse, name="arena_problem_print")
async def arena_problem_print(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render a standalone, print-friendly view of a problem.

    Shows the problem statement, samples (test cases or sample interactions), and
    resource limits without the surrounding chrome, so the user can print it from
    the browser.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author_info = result

    raw_sample_tcs = sorted([tc for tc in problem.test_cases if tc.is_sample], key=lambda tc: tc.ordinal)
    tc_dir = settings.PROBLEM_TESTCASE_DIR
    sample_test_cases = []
    for tc in raw_sample_tcs:

        def _read(ordinal: int = tc.ordinal) -> tuple[str, str]:
            return read_testcase_full(problem.id, ordinal, tc_dir)

        in_content, out_content = await anyio.to_thread.run_sync(_read)
        sample_test_cases.append(
            {
                "input_content": in_content,
                "output_content": out_content,
                "explanation": tc.explanation,
                "ordinal": tc.ordinal,
            }
        )

    # An interactive problem's public examples are conversations, not test cases.
    sample_interactions = await admin_problem_interaction_service.list_interactions(session, problem.id)

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_print.html",
            {
                "current_user": current_user,
                "problem": problem,
                "author_info": author_info,
                "sample_test_cases": sample_test_cases,
                "sample_interactions": sample_interactions,
                "has_custom_validator": problem.validator_type is ProblemValidatorType.INTERACTIVE,
            },
        )
    )


@router.get(
    "/problems/{arena_number:dbid}/rating-history",
    name="arena_problem_rating_history_public",
)
async def arena_problem_rating_history_public(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the rating history for a problem.

    Requires a logged-in user.  Only enabled problems are reachable.

    Args:
        arena_number: Public arena number of the problem.
        session: Async database session.

    Returns:
        JSONResponse: ``{"history": [{"ts": "<ISO8601>", "rating": <float>}, ...]}``
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    history = await problem_browse_service.get_problem_rating_history(session, problem.id)
    for row in history:
        row["ts_display"] = format_user_datetime(
            datetime.fromisoformat(str(row["ts"])),
            current_user,
            "%Y-%m-%d",
        )
    return JSONResponse({"history": history})


@router.get(
    "/problems/{arena_number:dbid}/statistics",
    response_class=HTMLResponse,
    name="arena_problem_statistics",
)
async def arena_problem_statistics(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Render the per-problem statistics page.

    The charts and tables are populated client-side from the precomputed
    statistics JSON endpoint and the existing rating-history endpoint.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        HTMLResponse: The rendered statistics page.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    rating_history_url = str(request.url_for("arena_problem_rating_history_public", arena_number=arena_number))
    stats_data_url = str(request.url_for("arena_problem_statistics_data", arena_number=arena_number))
    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))

    templates = request.app.state.arena_templates
    return _html(
        templates.TemplateResponse(
            request,
            "problems/problem_statistics.html",
            {
                "current_user": current_user,
                "problem": problem,
                "rating_history_url": rating_history_url,
                "stats_data_url": stats_data_url,
                "detail_url": detail_url,
            },
        )
    )


@router.get(
    "/problems/{arena_number:dbid}/statistics.json",
    name="arena_problem_statistics_data",
)
async def arena_problem_statistics_data(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Return the precomputed statistics payload for a problem.

    Requires a logged-in user.  Only enabled problems are reachable.  Returns
    ``{}`` when statistics have not been computed yet so the client can render
    an empty state.  Timestamps gain a ``*_display`` twin in the viewer's
    timezone, and each first/last solver gains a ``profile_url`` when the
    viewer may open that profile.

    Args:
        request: The current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        JSONResponse: The decorated statistics payload, or ``{}``.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    stats = await problem_stats_service.get_problem_statistics_for_viewer(
        session,
        problem.id,
        current_user,
        lambda user_id: str(request.url_for("arena_user_profile_public", user_id=user_id)),
    )
    return JSONResponse(stats)


@router.get(
    "/problems/{arena_number:dbid}/sample-testcases.zip",
    name="arena_problem_sample_testcases_zip",
    dependencies=[Depends(arena_problem_export_rate_limit)],
)
async def arena_problem_sample_testcases_zip(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download a ZIP archive of the sample test cases for a problem.

    Layout A format: ``in/001.in`` + ``out/001.out`` (ordinal-based naming,
    zero-padded to three digits).  Requires a logged-in user.

    Args:
        arena_number: Public arena number of the problem.
        session: Async database session.

    Returns:
        Response: application/zip attachment, or 404 when the problem is
            disabled/missing or has no sample test cases.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result
    sample_tcs = [tc for tc in problem.test_cases if tc.is_sample]
    if not sample_tcs:
        raise HTTPException(status_code=404, detail="No sample test cases available.")
    filename = f"sample-testcases-{arena_number}.zip"

    def _build_bytes() -> bytes:
        return problem_tc_export_service.build_sample_testcases_zip(
            problem.id,
            sample_tcs,
            settings.PROBLEM_TESTCASE_DIR,
            has_custom_validator=problem.validator_type is ProblemValidatorType.INTERACTIVE,
        )

    if cache_dir is not None:

        async def _build(destination: Path) -> None:
            data = await anyio.to_thread.run_sync(_build_bytes)
            await anyio.to_thread.run_sync(destination.write_bytes, data)

        archive_path = await ensure_cached_export(
            export_cache_dir(cache_dir),
            problem.id,
            problem.public_export_generation,
            _build,
            suffix=SAMPLE_CASES_SUFFIX,
        )
        # The archive belongs to the cache, so the response must not delete it.
        return FileResponse(archive_path, media_type="application/zip", filename=filename)

    zip_bytes = await anyio.to_thread.run_sync(_build_bytes)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/problems/{arena_number:dbid}/export",
    name="arena_problem_export",
    dependencies=[Depends(arena_problem_export_rate_limit)],
)
async def arena_problem_export(
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Download the public statement bundle for one problem.

    This mirrors the Contest side's participant-facing export: it is a
    contestant surface, not an admin one, and it ships the ``public`` package
    profile — statement, image, public test cases with their explanations, and
    sample interactions. It carries no ``problem.json``, no secret case, no
    limits, and no validator source, so it is deliberately **not** importable.

    Args:
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Async database session.

    Returns:
        Response: application/zip attachment, or 404 when the problem is
            disabled or missing.
    """
    cache_dir = settings.PUBLIC_PROBLEM_PACK_PATH
    if cache_dir is None and settings.ENVIRONMENT == Environment.PRODUCTION:
        raise HTTPException(status_code=503, detail=UNCACHED_IN_PRODUCTION_DETAIL)
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, author_info = result
    owner_name = (author_info.name if author_info else None) or ""
    filename = safe_package_filename(f"problem-{arena_number}-{problem.title}")

    async def _build(destination: Path) -> None:
        # The projection runs in a worker thread, where a lazy load would raise
        # MissingGreenlet: everything it touches must be resolved on the loop first.
        await session.refresh(problem, attribute_names=["sample_interactions"])
        await anyio.to_thread.run_sync(
            lambda: admin_problem_io_service.export_problem_package(
                problem,
                owner_name,
                settings.PROBLEM_TESTCASE_DIR,
                destination,
                profile="public",
            )
        )

    if cache_dir is not None:
        try:
            archive_path = await ensure_cached_export(
                export_cache_dir(cache_dir), problem.id, problem.public_export_generation, _build
            )
        except PackageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # The archive belongs to the cache, so the response must not delete it.
        return FileResponse(archive_path, media_type="application/zip", filename=filename)

    with temporary_package_path() as destination:
        try:
            await _build(destination)
        except PackageError as exc:
            destination.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FileResponse(
        destination,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(destination.unlink, missing_ok=True),
    )


@router.post("/problems/{arena_number:dbid}/submit", name="arena_problem_submit")
async def arena_problem_submit(
    request: Request,
    arena_number: DbId,
    flash: FlashDep,
    language_id: str = Form(default=""),
    source_code: str = Form(default=""),
    problem_set_id: str = Form(default=""),
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Accept a code submission for an Arena problem.

    Creates an ``arena_submissions`` row and an ``arena_submission_judgments``
    row in QUEUED state, commits the transaction, then enqueues the job for the
    autojudge worker.  Redirects to the user's submissions tab on success.

    ``language_id`` and ``source_code`` default to empty string so browsers can
    submit an empty textarea without a 422 — the service validates both fields
    and raises ``ArenaSubmissionServiceError`` which is caught and flashed back.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        flash: Flash message dependency.
        language_id: Selected language ID (from the submission form).
        source_code: Raw source code submitted by the user.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        Response: 303 redirect to submissions tab on success, or back to the
            problem detail page with a flash error on failure.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))
    bypass = current_user.role in {ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_JUDGE}
    try:
        creation = await create_arena_submission(
            session=session,
            user_id=current_user.id,
            problem_id=problem.id,
            language_id=language_id,
            source_code=source_code,
            problem_set_id=problem_set_id or None,
            bypass_rate_limit=bypass,
            rate_limit_window_minutes=settings.ARENA_RATE_LIMIT_WINDOW_MINUTES,
            rate_limit_max_submissions=settings.ARENA_RATE_LIMIT_MAX_SUBMISSIONS,
        )
    except ArenaSubmissionRateLimitError as exc:
        next_time = format_user_datetime(exc.next_allowed_at, current_user, "%H:%M:%S %Z")
        flash(f"Submission limit reached. You can submit again after {next_time}.", FlashCategory.DANGER)
        return RedirectResponse(url=detail_url, status_code=303)
    except ArenaSubmissionServiceError as exc:
        flash(str(exc), FlashCategory.DANGER)
        return RedirectResponse(url=detail_url, status_code=303)

    await session.commit()
    await enqueue_arena_submission_job(request.app.state.valkey_runtime, creation.job)

    if creation.rate_limit_exceeded:
        message = (
            f"Rate limit exceeded "
            f"({settings.ARENA_RATE_LIMIT_MAX_SUBMISSIONS} per "
            f"{settings.ARENA_RATE_LIMIT_WINDOW_MINUTES} min) — allowed as staff."
        )
        if creation.rate_limit_next_allowed_at is not None:
            next_time = format_user_datetime(creation.rate_limit_next_allowed_at, current_user, "%H:%M:%S %Z")
            message += f" A regular user could submit again after {next_time}."
        flash(message, FlashCategory.WARNING)

    profile_url = str(request.url_for("arena_user_profile")) + "?tab=submissions"
    return RedirectResponse(url=profile_url, status_code=303)


@router.post("/problems/{arena_number:dbid}/favorite", name="arena_problem_toggle_favorite")
async def arena_problem_toggle_favorite(
    request: Request,
    arena_number: DbId,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Toggle the favorite status of a problem for the current user.

    Returns JSON ``{"is_favorite": true/false}``.  Unknown or disabled problems
    receive a 404.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        JSONResponse: ``{"is_favorite": <bool>}`` on success.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    now_favorite = await arena_favorite_service.toggle_favorite(
        session,
        user_id=current_user.id,
        problem_id=problem.id,
    )
    await session.commit()
    return JSONResponse({"is_favorite": now_favorite})


@router.post("/problems/{arena_number:dbid}/request-removal", name="arena_problem_request_removal")
async def arena_problem_request_removal(
    request: Request,
    arena_number: DbId,
    flash: FlashDep,
    current_user: ArenaUser = Depends(require_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Handle a problem removal request submitted by the problem's owner.

    Only the problem owner without edit rights may trigger this flow. Sends a
    durable notification to every ARENA_ADMIN user linking them to the admin
    edit page.  Uses ``source_ref`` idempotency so repeated requests do not
    create duplicate notifications.

    Args:
        request: Current HTTP request.
        arena_number: Public arena number of the problem.
        flash: Flash message dependency.
        current_user: The authenticated Arena user (login required).
        session: Active database session.

    Returns:
        Response: 303 redirect to the problem detail page.
    """
    result = await _accessible_problem(session, arena_number, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Problem not found")
    problem, _ = result

    detail_url = str(request.url_for("arena_problem_detail", arena_number=arena_number))

    if current_user.id != problem.owner_id:
        raise HTTPException(status_code=403, detail="Not the problem owner")
    if current_user.role == ArenaRole.ARENA_ADMIN or current_user.can_edit:
        raise HTTPException(status_code=403, detail="Use the edit page to manage this problem")

    admin_rows = await session.execute(select(ArenaUser).where(ArenaUser.role == ArenaRole.ARENA_ADMIN))
    admins = admin_rows.scalars().all()

    edit_url = str(request.url_for("arena_admin_problem_edit", problem_id=problem.id))
    source_ref = f"problem-removal-request:{problem.id}:{current_user.id}"
    for admin in admins:
        await create_arena_notification(
            session,
            user_id=admin.id,
            notification_kind=ArenaNotificationKind.PROBLEM_REMOVAL_REQUEST,
            title="Problem removal requested",
            message=(f'{current_user.nome} requested removal of problem "#{problem.arena_number} — {problem.title}".'),
            target_url=edit_url,
            source_ref=source_ref,
        )

    await session.commit()
    flash("Your removal request has been sent to the administrators.", FlashCategory.SUCCESS)
    return RedirectResponse(url=detail_url, status_code=303)
