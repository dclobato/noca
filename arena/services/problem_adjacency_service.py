#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Catalogue neighbours with indexed number seeks and access-visible anchors."""

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem, ArenaRatingProblem
from arena.services.problem_catalogue_query import (
    apply_scope_filters,
    filtered_problem_ids,
    safe_sort,
    sort_terms,
)
from arena.services.problem_catalogue_types import RELEVANCE_SORT
from shared.enumerations import ProblemValidatorType, StatementLanguage


async def get_adjacent_problem_numbers(
    session: AsyncSession,
    arena_number: int,
    *,
    category_slugs: list[str] | None = None,
    collection_id: str | None = None,
    language: StatementLanguage | None = None,
    validator_type: ProblemValidatorType | None = None,
    source: str = "",
    search: str = "",
    sort_by: str = "",
) -> tuple[int | None, int | None]:
    """Return enabled, filtered neighbours around an already accessible problem.

    Number ordering uses two bounded seeks without search, or a single search
    aggregate, even when the current problem no longer matches the list. Other orderings include
    that one problem as a window anchor without making it a list result. The
    route must apply normal problem access before calling this function.

    Args:
        session: Active database session.
        arena_number: Public number of the access-checked current problem.
        category_slugs: Category OR-filter from the originating list.
        collection_id: Resolved fixed collection scope, or no scope.
        language: Optional statement language.
        validator_type: Optional stored judge type.
        source: Normalized exact-source filter from the originating list.
        search: Originating catalogue search.
        sort_by: Selected sort, or the catalogue's search-aware default.

    Returns:
        Previous and next public numbers in catalogue order, if any.
    """
    effective_sort = safe_sort(sort_by, search)
    number_sort = effective_sort in {"number_asc", "number_desc"}
    ids = None
    if search.strip() or not number_sort:
        ids = (
            await filtered_problem_ids(
                session,
                search=search,
                category_slugs=category_slugs,
                collection_id=collection_id,
                language=language,
                validator_type=validator_type,
                source=source,
            )
        ).cte("filtered_neighbours")

    if number_sort:
        if ids is None:
            # The common case keeps the arena_number index usable and avoids
            # ratings, solver aggregates, relevance scoring and window sorting.
            candidates = apply_scope_filters(
                select(ArenaProblem.arena_number).where(ArenaProblem.enabled.is_(True)),
                category_slugs=category_slugs,
                collection_id=collection_id,
                language=language,
                validator_type=validator_type,
                source=source,
            )
        else:
            # Evaluate the search once while finding both sides in one scan.
            number = ArenaProblem.arena_number
            lower, upper = (
                await session.execute(
                    select(
                        func.max(case((number < arena_number, number))),
                        func.min(case((number > arena_number, number))),
                    ).join(ids, ids.c.id == ArenaProblem.id)
                )
            ).one()
            return (upper, lower) if effective_sort == "number_desc" else (lower, upper)
        lower = await session.scalar(
            candidates.where(ArenaProblem.arena_number < arena_number)
            .order_by(ArenaProblem.arena_number.desc())
            .limit(1)
        )
        upper = await session.scalar(
            candidates.where(ArenaProblem.arena_number > arena_number)
            .order_by(ArenaProblem.arena_number.asc())
            .limit(1)
        )
        return (upper, lower) if effective_sort == "number_desc" else (lower, upper)

    assert ids is not None
    # Deduplicate the anchor ID before joining the full rows. The window sees
    # only the filtered catalogue plus this one access-checked problem.
    candidate_ids = (
        select(ids.c.id).union(select(ArenaProblem.id).where(ArenaProblem.arena_number == arena_number)).subquery()
    )
    candidates_with_anchor = select(ArenaProblem.arena_number.label("number")).join(
        candidate_ids, candidate_ids.c.id == ArenaProblem.id
    )
    if effective_sort == RELEVANCE_SORT:
        candidates_with_anchor = candidates_with_anchor.outerjoin(ids, ids.c.id == ArenaProblem.id)
    # Only sorts that read the cached rating row pay for its join.
    if effective_sort.startswith(("rating_", "solvers_", "favorites_")):
        candidates_with_anchor = candidates_with_anchor.outerjoin(
            ArenaRatingProblem, ArenaRatingProblem.problem_id == ArenaProblem.id
        )
    order = sort_terms(effective_sort, ids if effective_sort == RELEVANCE_SORT else None)
    ordered = candidates_with_anchor.add_columns(
        func.lag(ArenaProblem.arena_number).over(order_by=order).label("previous"),
        func.lead(ArenaProblem.arena_number).over(order_by=order).label("following"),
    ).subquery()
    row = (
        await session.execute(select(ordered.c.previous, ordered.c.following).where(ordered.c.number == arena_number))
    ).one_or_none()
    return (row[0], row[1]) if row else (None, None)
