#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Immutable public catalogue projections and its sort contract."""

from dataclasses import dataclass
from datetime import datetime

from arena.services.problem_list_query_service import ProblemListCategory
from shared.services.arena_difficulty_display import DifficultyDisplay


@dataclass(frozen=True)
class AuthorInfo:
    """Display information about a problem's author for the detail page.

    Attributes:
        name: Author's full display name, or ``None`` if the author record is missing.
        affiliation_name: Name of the author's affiliated institution, or ``None``.
        affiliation_country_code: ISO 3166-1 alpha-2 code for the affiliation's country, or ``None``.
        affiliation_subdivision_code: ISO 3166-2 code for the affiliation's
            subdivision, or ``None``.
    """

    name: str | None
    affiliation_name: str | None
    affiliation_country_code: str | None
    affiliation_subdivision_code: str | None


@dataclass(frozen=True)
class CollectionCard:
    """Collection index identity, description source, revision and enabled count."""

    id: str
    name: str
    slug: str
    problem_count: int
    description: str
    has_logo: bool
    updated_at: datetime


# Single source of truth for the public problem-list sort contract; the public
# route imports these rather than restating them.
DEFAULT_SORT = "number_asc"
RELEVANCE_SORT = "relevance"
VALID_SORTS = frozenset(
    {
        RELEVANCE_SORT,
        "title_asc",
        "title_desc",
        "number_asc",
        "number_desc",
        "rating_asc",
        "rating_desc",
        "solvers_asc",
        "solvers_desc",
        "favorites_asc",
        "favorites_desc",
        "source_asc",
        "source_desc",
    }
)

_PUBLIC_PER_PAGE = 25


@dataclass(frozen=True)
class PublicProblemListItem:
    """Single row in the public problem list page.

    Attributes:
        id: Problem UUID.
        arena_number: Sequential public problem number.
        title: Problem title.
        difficulty: Evidence-gated difficulty presentation (measured value or
            the unknown state when too few users have attempted the problem).
        categories: Categories linked to this problem.
        author_name: Display name of the problem author, or ``None`` if missing.
        is_favorite: Whether the viewing user has favorited this problem.
        ac_rate: Fraction of users who solved the problem (0.0–1.0), or ``None``
            if no rating data is available yet.
        is_solved: Whether the viewing user has a first-AC record for this problem.
        solved: Distinct non-owner solvers at the last rating cycle, or
            ``None`` when the cached count is zero or no rating row exists.
        has_custom_validator: Whether the problem's stored strategy is interactive.
        has_output_checker: Whether the problem's stored strategy is an output checker.
        favorites: Number of users who have favorited this problem.
        source: Where the problem comes from (contest, book, ...), or ``None``.
    """

    id: str
    arena_number: int
    title: str
    difficulty: DifficultyDisplay
    categories: list[ProblemListCategory]
    author_name: str | None
    is_favorite: bool = False
    ac_rate: float | None = None
    is_solved: bool = False
    solved: int | None = None
    has_custom_validator: bool = False
    favorites: int = 0
    source: str | None = None
    has_output_checker: bool = False
