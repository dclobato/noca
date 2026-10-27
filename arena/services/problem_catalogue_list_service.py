#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Paginated narrow projections of the public Arena catalogue."""

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem, ArenaRatingProblem
from arena.services.pagination_service import Pagination, PaginationParams, clamp_page
from arena.services.problem_catalogue_query import filtered_problem_ids, sort_terms
from arena.services.problem_catalogue_types import DEFAULT_SORT, RELEVANCE_SORT, VALID_SORTS, PublicProblemListItem
from arena.services.problem_list_query_service import categories_by_problem_id
from shared.db_schema.arena import arena_problem_favorites as _favorites_table
from shared.db_schema.arena import arena_problem_solvers as _solvers_table
from shared.db_schema.arena import arena_users as _users_table
from shared.enumerations import ProblemValidatorType, StatementLanguage
from shared.services.arena_difficulty_display import difficulty_display

_PUBLIC_PER_PAGE = 25


async def list_enabled_problems_paginated(
    session: AsyncSession,
    *,
    page: int,
    per_page: int = _PUBLIC_PER_PAGE,
    search: str = "",
    category_slugs: list[str] | None = None,
    collection_id: str | None = None,
    language: StatementLanguage | None = None,
    validator_type: ProblemValidatorType | None = None,
    sort_by: str = "",
    user_id: str | None = None,
) -> Pagination[PublicProblemListItem]:
    """Return a paginated list of enabled problems with search and filter support.

    Search covers arena number, title, statement, source, and the resolved author name.
    Category filter uses OR semantics: a problem may belong to any selected category.
    The collection filter is a separate axis and narrows (ANDs with) that set: a
    problem belongs to at most one collection.

    Args:
        session: Active async database session.
        page: 1-based page number.
        per_page: Number of items per page (default 25).
        search: Hybrid search applied to number, title, statement, source, and author name.
        category_slugs: Require ANY listed category slug (OR semantics). None = no filter.
        collection_id: Restrict to problems filed under this collection. None = no filter.
            Callers resolve the slug themselves so an unknown one can 404 rather
            than silently render an empty, unnamed scope.
        language: Restrict to problems whose statement is in this language. None = no filter.
        validator_type: Restrict to problems judged by this strategy. None = no filter.
        sort_by: One of the ``VALID_SORTS`` values.
        user_id: When provided, populate ``is_favorite`` for each row.

    Returns:
        Pagination[PublicProblemListItem]: Paginated result with problem rows.
    """
    normalized_search = search.strip()
    default_sort = RELEVANCE_SORT if normalized_search else DEFAULT_SORT
    effective_sort = sort_by if sort_by in VALID_SORTS else default_sort
    if effective_sort == RELEVANCE_SORT and not normalized_search:
        effective_sort = DEFAULT_SORT
    params = PaginationParams(page=max(1, page), per_page=max(1, per_page))

    # Keep this statement filter-only. The count must not inherit display
    # joins, aggregates, or correlated projections.
    filtered_ids_stmt = await filtered_problem_ids(
        session,
        search=search,
        category_slugs=category_slugs,
        collection_id=collection_id,
        language=language,
        validator_type=validator_type,
    )
    count_stmt = select(func.count()).select_from(filtered_ids_stmt.subquery())
    total: int = (await session.execute(count_stmt)).scalar_one()

    # Clamp to the pages that actually exist before the offset is computed, as
    # every other paginated service here does.  Without it a large page number
    # becomes an out-of-range SQL OFFSET, which PostgreSQL rejects and which
    # surfaces as a 503 rather than an empty last page.
    params = PaginationParams(
        page=clamp_page(params.page, total=total, per_page=params.per_page),
        per_page=params.per_page,
    )

    solver_count = func.coalesce(ArenaRatingProblem.solved_users, 0)
    favorite_count = func.coalesce(ArenaRatingProblem.favorite_users, 0)
    resolved_author_name = case(
        (ArenaProblem.author_is_owner.is_(True), _users_table.c.nome),
        else_=ArenaProblem.author,
    ).label("author_name")
    # The public "interactive problem" marker follows the stored strategy: a
    # problem whose validator source was removed is still interactive, and a
    # stale validator row never makes a standard problem look like one.
    has_custom_validator = (ArenaProblem.validator_type == ProblemValidatorType.INTERACTIVE).label(
        "has_custom_validator"
    )
    filtered_ids = filtered_ids_stmt.subquery()
    display_statement = (
        select(
            ArenaProblem.id,
            ArenaProblem.arena_number,
            ArenaProblem.title,
            resolved_author_name,
            solver_count.label("solver_count"),
            favorite_count.label("favorite_count"),
            ArenaRatingProblem.rating.label("rating_value"),
            ArenaRatingProblem.attempted_users,
            ArenaRatingProblem.solved_users,
            ArenaProblem.expected_difficulty,
            has_custom_validator,
        )
        .join(filtered_ids, filtered_ids.c.id == ArenaProblem.id)
        .outerjoin(ArenaRatingProblem, ArenaProblem.id == ArenaRatingProblem.problem_id)
        .outerjoin(_users_table, ArenaProblem.owner_id == _users_table.c.id)
    )
    paginated = (
        display_statement.order_by(*sort_terms(effective_sort, filtered_ids if normalized_search else None))
        .offset(params.offset)
        .limit(params.per_page)
    )
    # Every display join is one-to-one, so the statement
    # cannot fan out and Result.unique() would only conceal a future bad join.
    rows = list((await session.execute(paginated)).all())
    page_problem_ids = [row.id for row in rows]
    categories = await categories_by_problem_id(session, page_problem_ids)

    # Solver and favorite counts are the rating cycle's cache on the joined
    # rating row; the viewer's own favorite and solved markers stay live.
    favorite_ids: set[str] = set()
    solved_ids: set[str] = set()
    if rows and user_id:
        fav_rows = (
            await session.execute(
                select(_favorites_table.c.problem_id).where(
                    _favorites_table.c.user_id == user_id,
                    _favorites_table.c.problem_id.in_(page_problem_ids),
                )
            )
        ).all()
        favorite_ids = {r[0] for r in fav_rows}

        solved_rows = (
            await session.execute(
                select(_solvers_table.c.problem_id).where(
                    _solvers_table.c.user_id == user_id,
                    _solvers_table.c.problem_id.in_(page_problem_ids),
                )
            )
        ).all()
        solved_ids = {r[0] for r in solved_rows}

    items: list[PublicProblemListItem] = []
    for row in rows:
        solver_count_value = int(row.solver_count or 0)
        if row.rating_value is None:
            ac_rate = None
        else:
            ac_rate = row.solved_users / row.attempted_users if row.attempted_users else 0.0
        items.append(
            PublicProblemListItem(
                id=row.id,
                arena_number=row.arena_number,
                title=row.title,
                difficulty=difficulty_display(row.rating_value, row.attempted_users, row.expected_difficulty),
                categories=categories.get(row.id, []),
                author_name=row.author_name,
                is_favorite=row.id in favorite_ids,
                ac_rate=ac_rate,
                is_solved=row.id in solved_ids,
                solved=solver_count_value if solver_count_value > 0 else None,
                has_custom_validator=row.has_custom_validator,
                favorites=int(row.favorite_count or 0),
            )
        )

    return Pagination(items=items, page=params.page, per_page=params.per_page, total=total)
