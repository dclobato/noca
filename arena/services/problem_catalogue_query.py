#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared catalogue predicates and deterministic ordering for list and neighbours."""

from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCategory, ArenaProblem, ArenaRatingProblem
from arena.services.problem_catalogue_types import DEFAULT_SORT, RELEVANCE_SORT, VALID_SORTS
from arena.services.problem_search_service import prepare_problem_search
from arena.services.problem_source_filter import source_filter_clause
from shared.db_schema.arena import arena_problem_category_map as _cat_map_table
from shared.db_schema.arena import arena_users as _users_table
from shared.enumerations import ProblemValidatorType, StatementLanguage


def safe_sort(
    sort_by: str | None,
    search: str = "",
    *,
    valid_sorts: frozenset[str] = VALID_SORTS,
    default_sort: str = DEFAULT_SORT,
) -> str:
    """Normalize a list sort using relevance only when searching.

    Args:
        sort_by: Requested sort key, or None for the search-aware default.
        search: Search text; whitespace alone does not enable relevance.
        valid_sorts: Sort keys offered by the calling list.
        default_sort: Fallback when no search is active.

    Returns:
        An allowed sort key, with relevance reserved for active searches.
    """
    searching = bool(search.strip())
    default = RELEVANCE_SORT if searching and RELEVANCE_SORT in valid_sorts else default_sort
    if sort_by not in valid_sorts or (sort_by == RELEVANCE_SORT and not searching):
        return default
    return sort_by


def apply_scope_filters(
    stmt: Select[Any],
    *,
    category_slugs: list[str] | None,
    collection_id: str | None,
    language: StatementLanguage | None,
    validator_type: ProblemValidatorType | None = None,
    source: str = "",
) -> Select[Any]:
    """Narrow a statement to the problems the catalogue is currently showing.

    Shared by the list and by its prev/next neighbours so the two cannot
    disagree about which problems are in view: walking out of the filtered set
    from a problem's detail page is the same bug as showing the wrong rows.

    Args:
        stmt: A select over ``ArenaProblem``.
        category_slugs: Require ANY listed slug (OR semantics). None = no filter.
        collection_id: Restrict to one collection. None = no filter.
        language: Restrict to one statement language. None = no filter.
        validator_type: Restrict to one judge type (stored strategy). None = no filter.
        source: Normalized exact-source filter (see ``problem_source_filter``). "" = no filter.

    Returns:
        Select: The statement with the active scope filters applied.
    """
    source_clause = source_filter_clause(source)
    if source_clause is not None:
        stmt = stmt.where(source_clause)

    if language is not None:
        stmt = stmt.where(ArenaProblem.statement_language == language)

    if validator_type is not None:
        stmt = stmt.where(ArenaProblem.validator_type == validator_type)

    if category_slugs:
        effective_slugs = list(dict.fromkeys(slug.strip().lower() for slug in category_slugs if slug.strip()))
        if effective_slugs:
            # OR semantics: one matching category row is enough to include the problem.
            matching_category = (
                select(_cat_map_table.c.category_id)
                .select_from(_cat_map_table.join(ArenaCategory, _cat_map_table.c.category_id == ArenaCategory.id))
                .where(
                    _cat_map_table.c.problem_id == ArenaProblem.id,
                    ArenaCategory.slug.in_(effective_slugs),
                )
            )
            stmt = stmt.where(matching_category.exists())

    if collection_id is not None:
        stmt = stmt.where(ArenaProblem.collection_id == collection_id)

    return stmt


async def filtered_problem_ids(
    session: AsyncSession,
    *,
    search: str = "",
    category_slugs: list[str] | None = None,
    collection_id: str | None = None,
    language: StatementLanguage | None = None,
    validator_type: ProblemValidatorType | None = None,
    source: str = "",
) -> Select[Any]:
    """Build the catalogue's filter-only ID and optional relevance projection."""
    normalized_search = search.strip()
    stmt = apply_scope_filters(
        select(ArenaProblem.id).where(ArenaProblem.enabled.is_(True)),
        category_slugs=category_slugs,
        collection_id=collection_id,
        language=language,
        validator_type=validator_type,
        source=source,
    )

    if normalized_search:
        search_expressions = await prepare_problem_search(session, normalized_search)
        stmt = (
            stmt.outerjoin(
                _users_table,
                ArenaProblem.owner_id == _users_table.c.id,
            )
            .add_columns(
                search_expressions.exact_number_match.label("exact_number_match"),
                search_expressions.full_text_match.label("full_text_match"),
                search_expressions.full_text_rank.label("full_text_rank"),
                search_expressions.trigram_rank.label("trigram_rank"),
            )
            .where(search_expressions.predicate)
        )

    return stmt


def sort_terms(sort_by: str, relevance: Any | None = None) -> tuple[Any, ...]:
    """Return identical stable sort terms for pagination and window adjacency.

    The public catalogue, its Previous/Next navigation, and the admin problem
    list all order through this one table, so a sort key means the same thing
    everywhere. Each list still owns the subset of keys it offers.

    Rating, solver, and favorite sorts read the outer-joined rating row; the
    caller joins it. Solver and favorite counts are the rating cycle's cache.
    Source sorts are case-insensitive, and problems without a source (``NULL``
    or blank) come last in both directions.

    Args:
        sort_by: Effective sort key from the caller's ``VALID_SORTS``.
        relevance: Filtered-ID subquery carrying search ranks, when searching.

    Returns:
        tuple: ORDER BY terms ending in a deterministic number tiebreaker.
    """
    number = ArenaProblem.arena_number
    if sort_by == RELEVANCE_SORT and relevance is not None:
        return (
            func.coalesce(relevance.c.exact_number_match, False).desc(),
            func.coalesce(relevance.c.full_text_match, False).desc(),
            func.coalesce(relevance.c.full_text_rank, 0.0).desc(),
            func.coalesce(relevance.c.trigram_rank, 0.0).desc(),
            number.asc(),
        )
    solver_count = func.coalesce(ArenaRatingProblem.solved_users, 0)
    favorite_count = func.coalesce(ArenaRatingProblem.favorite_users, 0)
    source = func.lower(func.nullif(func.trim(ArenaProblem.source), ""))
    primary = {
        "title_desc": func.lower(ArenaProblem.title).desc(),
        "title_asc": func.lower(ArenaProblem.title).asc(),
        "number_asc": number.asc(),
        "number_desc": number.desc(),
        "rating_asc": ArenaRatingProblem.rating.asc().nulls_last(),
        "rating_desc": ArenaRatingProblem.rating.desc().nulls_first(),
        "solvers_asc": solver_count.asc(),
        "solvers_desc": solver_count.desc(),
        "favorites_asc": favorite_count.asc(),
        "favorites_desc": favorite_count.desc(),
        "source_asc": source.asc().nulls_last(),
        "source_desc": source.desc().nulls_last(),
    }
    if sort_by in {"number_asc", "number_desc"}:
        return (primary[sort_by],)
    return (primary.get(sort_by, primary["title_asc"]), number.asc())
