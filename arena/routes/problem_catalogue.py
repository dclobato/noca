#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public catalogue, path-scoped collections and legacy-list redirects."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.database import get_db
from arena.dependencies.auth import get_current_arena_user, require_arena_user
from arena.models.arena_users import ArenaUser
from arena.routes.problem_view_helpers import _html
from arena.services import (
    admin_collection_service,
    problem_browse_service,
)
from arena.services.pagination_service import parse_page
from arena.services.problem_catalogue_query import safe_sort as _safe_sort
from arena.services.problem_source_filter import (
    list_source_options,
    normalize_source_filter,
    source_select_choices,
)
from arena.services.statement_language_service import safe_statement_language
from shared.enumerations import (
    StatementLanguage,
)
from shared.services.problem_definition_view import judge_type_filter_options, safe_validator_type
from shared.services.security_headers import allow_external_images

router = APIRouter(tags=["arena-problems"])


@router.get("/problems/c/{slug}", response_class=HTMLResponse, name="arena_collection_problem_list")
@router.get("/problems", response_class=HTMLResponse, name="arena_problem_list")
async def arena_problem_list(
    request: Request,
    search: str = "",
    sort_by: str | None = None,
    category_slugs: list[str] | None = Query(None),
    collection: str = "",
    language: str = "",
    judge_type: str = "",
    source: str = "",
    # Deliberately unbounded here rather than a bounded PageNumber: this public
    # list has always been forgiving about the page (?page=0 shows page one), and
    # parse_page below now caps the value while clamp_page in the service bounds
    # it to the pages that exist, so a hostile page can no longer reach an OFFSET.
    page: int = 1,
    current_user: ArenaUser | None = Depends(get_current_arena_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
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
        judge_type: Judge-type (validator strategy) filter; an unknown value means
            "all judge types". Not named ``validator_type``, which the admin
            creation route already uses as a path parameter.
        source: Exact stored-source filter; ``__none__`` lists problems without one.
            Unlike the search, it never matches partially. An unknown value is still
            applied, so a stale link shows an empty list rather than everything.
        page: 1-based page number.
        current_user: Authenticated ``ArenaUser`` or ``None`` for guests.
        session: Async database session.
    """
    effective_sort = _safe_sort(sort_by, search)
    effective_page = parse_page(page)
    effective_language = safe_statement_language(language)
    effective_judge_type = safe_validator_type(judge_type)
    effective_source = normalize_source_filter(source)

    # Resolve the scope once, here: the header needs the row anyway, and an
    # unknown slug must 404 rather than render an empty page under no name.
    path_slug = request.path_params.get("slug")
    scoped_collection = await admin_collection_service.get_collection_by_slug(session, path_slug or collection)
    if (path_slug or collection.strip()) and scoped_collection is None:
        raise HTTPException(status_code=404, detail="Collection not found")

    if scoped_collection is not None and path_slug is None:
        supported = {"search", "category_slugs", "language", "judge_type", "source", "sort_by", "page"}
        pairs = [(key, value) for key, value in request.query_params.multi_items() if key in supported]
        target = str(request.url_for("arena_collection_problem_list", slug=scoped_collection.slug))
        return RedirectResponse(target + ("?" + urlencode(pairs) if pairs else ""), status_code=302)

    pagination = await problem_browse_service.list_enabled_problems_paginated(
        session,
        page=effective_page,
        per_page=25,
        search=search,
        category_slugs=category_slugs or None,
        collection_id=scoped_collection.id if scoped_collection else None,
        language=effective_language,
        validator_type=effective_judge_type,
        source=effective_source,
        sort_by=effective_sort,
        user_id=current_user.id if current_user else None,
    )
    all_categories = await problem_browse_service.get_all_categories(session)
    # Options follow visibility (enabled, and the collection on its page), never the
    # other active filters, so the select stays stable while the list narrows.
    source_options = await list_source_options(
        session,
        enabled_only=True,
        collection_id=scoped_collection.id if scoped_collection else None,
    )

    # Build the query-string fragment that detail links carry back to the list,
    # so the "Back to list" button can reconstruct the exact filtered/sorted state.
    back_params: dict[str, str] = {"back_page": str(effective_page), "back_sort_by": effective_sort}
    if search:
        back_params["back_search"] = search
    if effective_language is not None:
        back_params["back_language"] = effective_language.value
    if effective_judge_type is not None:
        back_params["back_judge_type"] = effective_judge_type.value
    if effective_source:
        back_params["back_source"] = effective_source
    back_params_qs = urlencode(back_params)
    if category_slugs:
        back_params_qs += "&" + urlencode({"back_category_slugs": category_slugs}, doseq=True)

    templates = request.app.state.arena_templates
    response = _html(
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
                "scoped_collection": scoped_collection,
                "collection_page": path_slug is not None,
                "language": effective_language.value if effective_language else "",
                "statement_languages": list(StatementLanguage),
                "judge_type": effective_judge_type.value if effective_judge_type else "",
                "judge_type_options": judge_type_filter_options(),
                "source": effective_source,
                "source_choices": source_select_choices(source_options, effective_source),
                "page": effective_page,
                "back_params_qs": back_params_qs,
            },
        )
    )

    return allow_external_images(response) if path_slug is not None else response


@router.get("/problems/c/{slug}/", include_in_schema=False)
async def collection_trailing_slash(
    request: Request,
    slug: str,
    current_user: ArenaUser = Depends(require_arena_user),
) -> Response:
    """Authenticate trailing-slash variants before normalizing to the public page."""
    target = str(request.url_for("arena_collection_problem_list", slug=slug))
    return RedirectResponse(target + ("?" + request.url.query if request.url.query else ""), status_code=307)
