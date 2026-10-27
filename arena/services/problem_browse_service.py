#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public-facing service for browsing enabled Arena problems.

Only ``enabled=True`` problems are exposed by any function here.
No ownership or role filtering applies; this module is for the public
problem list and detail pages.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, selectinload

from arena.models.arena_problems import ArenaCategory, ArenaCollection, ArenaProblem, ArenaRatingProblem
from arena.services.problem_adjacency_service import get_adjacent_problem_numbers as get_adjacent_problem_numbers
from arena.services.problem_catalogue_list_service import (
    list_enabled_problems_paginated as list_enabled_problems_paginated,
)
from arena.services.problem_catalogue_types import (
    DEFAULT_SORT as DEFAULT_SORT,
)
from arena.services.problem_catalogue_types import (
    RELEVANCE_SORT as RELEVANCE_SORT,
)
from arena.services.problem_catalogue_types import (
    VALID_SORTS as VALID_SORTS,
)
from arena.services.problem_catalogue_types import (
    AuthorInfo as AuthorInfo,
)
from arena.services.problem_catalogue_types import (
    CollectionCard as CollectionCard,
)
from arena.services.problem_catalogue_types import (
    PublicProblemListItem as PublicProblemListItem,
)
from shared.db_schema.arena import arena_affiliations as _affiliations_table
from shared.db_schema.arena import arena_problem_favorites as _favorites_table
from shared.db_schema.arena import arena_problem_solvers as _solvers_table
from shared.db_schema.arena import arena_problem_tried as _tried_table
from shared.db_schema.arena import arena_problems as _problems_table
from shared.db_schema.arena import arena_users as _users_table
from shared.db_schema.arena.arena_rating_history import arena_problem_rating_history
from shared.enumerations import ArenaRole


@dataclass(frozen=True)
class LatestProblemItem:
    """Latest (most recently created or edited) problem for dashboard display.

    Attributes:
        arena_number: Public problem number (e.g. 1042).
        title: Problem title.
        updated_at: Timestamp of the problem's last edit (equals its creation
            time until it is first edited).
    """

    arena_number: int
    title: str
    updated_at: datetime


async def get_latest_problems(
    session: AsyncSession,
    *,
    limit: int = 10,
) -> list[LatestProblemItem]:
    """Return the ``limit`` most recently created or edited enabled problems.

    Problems are ordered by ``updated_at`` descending.  Because ``updated_at``
    is initialized equal to ``created_at`` on insert and bumped on every edit,
    this ordering surfaces both newly created and recently edited problems.

    Args:
        session: Active async database session.
        limit: Maximum number of problems to return (default 10).

    Returns:
        List of ``LatestProblemItem`` ordered newest-edit first.  May contain
        fewer than ``limit`` if the total pool of enabled problems is smaller.
    """
    stmt = (
        select(
            ArenaProblem.arena_number,
            ArenaProblem.title,
            ArenaProblem.updated_at,
        )
        .where(ArenaProblem.enabled.is_(True))
        .order_by(ArenaProblem.updated_at.desc())
        .limit(limit)
    )
    rows = list((await session.execute(stmt)).all())
    return [
        LatestProblemItem(
            arena_number=row.arena_number,
            title=row.title,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


async def get_enabled_problem_by_number(
    session: AsyncSession,
    arena_number: int,
    *,
    viewer_id: str | None = None,
    viewer_role: ArenaRole | None = None,
    viewer_can_edit: bool = False,
) -> tuple[ArenaProblem, AuthorInfo] | None:
    """Fetch a public problem or one the viewer may access through history.

    Args:
        session: Active async database session.
        arena_number: Public sequential reference number.

    Returns:
        Tuple of ``(ArenaProblem, AuthorInfo)`` or ``None`` if not found / disabled.
    """
    stmt = (
        select(
            ArenaProblem,
            _users_table.c.nome.label("author_name"),
            _affiliations_table.c.name.label("affiliation_name"),
            _affiliations_table.c.country_code.label("affiliation_country_code"),
            _affiliations_table.c.subdivision_code.label("affiliation_subdivision_code"),
        )
        .outerjoin(ArenaRatingProblem, ArenaProblem.id == ArenaRatingProblem.problem_id)
        .outerjoin(_users_table, ArenaProblem.owner_id == _users_table.c.id)
        .outerjoin(
            _affiliations_table,
            _affiliations_table.c.id == _users_table.c.affiliation_id,
        )
        .options(
            contains_eager(ArenaProblem.rating),
            selectinload(ArenaProblem.categories),
            selectinload(ArenaProblem.collection),
            selectinload(ArenaProblem.test_cases),
            selectinload(ArenaProblem.custom_validator),
        )
        .where(ArenaProblem.arena_number == arena_number)
    )
    row = (await session.execute(stmt)).unique().one_or_none()
    if row is None:
        return None
    (
        problem,
        owner_name,
        affiliation_name,
        affiliation_country_code,
        affiliation_subdivision_code,
    ) = row
    if not problem.enabled or problem.retired_at is not None:
        if viewer_id is None or viewer_role is None:
            return None
        from arena.services.problem_access_service import can_view_problem

        if not await can_view_problem(
            session,
            problem,
            viewer_id=viewer_id,
            viewer_role=viewer_role,
            viewer_can_edit=viewer_can_edit,
        ):
            return None
    if not problem.author_is_owner:
        return problem, AuthorInfo(
            name=problem.author,
            affiliation_name=None,
            affiliation_country_code=None,
            affiliation_subdivision_code=None,
        )
    return problem, AuthorInfo(
        name=owner_name,
        affiliation_name=affiliation_name,
        affiliation_country_code=affiliation_country_code,
        affiliation_subdivision_code=affiliation_subdivision_code,
    )


async def get_all_categories(session: AsyncSession) -> list[ArenaCategory]:
    """Return all categories ordered by name, for the filter dropdown.

    Args:
        session: Active async database session.

    Returns:
        list[ArenaCategory]: All categories sorted alphabetically by name.
    """
    result = await session.execute(select(ArenaCategory).order_by(func.lower(ArenaCategory.name)))
    return list(result.scalars())


async def get_all_collections(session: AsyncSession) -> list[ArenaCollection]:
    """Return collection records ordered by name for catalogue consumers.

    Args:
        session: Active async database session.

    Returns:
        list[ArenaCollection]: All collections sorted alphabetically by name.
    """
    result = await session.execute(select(ArenaCollection).order_by(func.lower(ArenaCollection.name)))
    return list(result.scalars())


async def list_collections_with_counts(session: AsyncSession) -> list[CollectionCard]:
    """Return every collection with its enabled-problem count, for the index page.

    Only ``enabled=True`` problems are counted, matching the rest of this module:
    a card must not advertise problems the catalogue will not show.

    Args:
        session: Active async database session.

    Returns:
        list[CollectionCard]: Collection cards sorted alphabetically by name.
    """
    problem_count = func.count(_problems_table.c.id).label("problem_count")
    query = (
        select(ArenaCollection, problem_count)
        .outerjoin(
            _problems_table,
            (_problems_table.c.collection_id == ArenaCollection.id) & (_problems_table.c.enabled.is_(True)),
        )
        .group_by(ArenaCollection.id)
        .order_by(func.lower(ArenaCollection.name))
    )
    return [
        CollectionCard(
            id=collection.id,
            name=collection.name,
            slug=collection.slug,
            problem_count=count,
            description=collection.description,
            has_logo=collection.has_logo,
            updated_at=collection.updated_at,
        )
        for collection, count in (await session.execute(query)).all()
    ]


async def get_user_problem_status(
    session: AsyncSession,
    *,
    user_id: str,
    problem_id: str,
) -> tuple[datetime | None, datetime | None, bool]:
    """Return the solved_at, tried_at, and is_favorite status for a user–problem pair.

    Args:
        session: Active async database session.
        user_id: UUID of the Arena user.
        problem_id: UUID of the ArenaProblem.

    Returns:
        Tuple of ``(solved_at, tried_at, is_favorite)`` where datetimes may be
        ``None`` if the user has no record for that problem.
    """
    solved_row = (
        await session.execute(
            select(_solvers_table.c.solved_at).where(
                _solvers_table.c.user_id == user_id,
                _solvers_table.c.problem_id == problem_id,
            )
        )
    ).one_or_none()

    tried_row = (
        await session.execute(
            select(_tried_table.c.last_tried_at).where(
                _tried_table.c.user_id == user_id,
                _tried_table.c.problem_id == problem_id,
            )
        )
    ).one_or_none()

    fav_row = (
        await session.execute(
            select(_favorites_table.c.problem_id).where(
                _favorites_table.c.user_id == user_id,
                _favorites_table.c.problem_id == problem_id,
            )
        )
    ).one_or_none()

    solved_at = solved_row[0] if solved_row else None
    tried_at = tried_row[0] if tried_row else None
    return solved_at, tried_at, fav_row is not None


async def get_problem_rating_history(
    session: AsyncSession,
    problem_id: str,
) -> list[dict[str, object]]:
    """Return rating history for a problem for the last 24 months.

    Rating values are converted from the internal [1, 100] scale to the
    user-facing display scale [0.1, 10.0] by dividing by 10.

    Args:
        session: Active async database session.
        problem_id: UUID of the ArenaProblem.

    Returns:
        list[dict]: Each item has ``ts`` (ISO-8601 string) and ``rating`` (float).
    """
    cutoff = datetime.now(tz=UTC) - timedelta(days=730)
    stmt = (
        select(
            arena_problem_rating_history.c.computed_at,
            arena_problem_rating_history.c.rating,
        )
        .where(
            arena_problem_rating_history.c.problem_id == problem_id,
            arena_problem_rating_history.c.computed_at >= cutoff,
        )
        .order_by(arena_problem_rating_history.c.computed_at.asc())
    )
    rows = (await session.execute(stmt)).fetchall()
    return [{"ts": row.computed_at.isoformat(), "rating": row.rating / 10.0} for row in rows]
