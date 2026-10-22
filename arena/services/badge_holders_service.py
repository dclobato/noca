#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Random sample of the users who hold one Arena badge, filtered per viewer.

The profile badge holders modal shows at most :data:`BADGE_HOLDER_SAMPLE_SIZE` holders,
drawn afresh on every request. Eligibility is decided in SQL **before** the
random ordering and the limit, so a hidden holder can never occupy a slot and
never reaches the response:

- A regular viewer sees only holders whose public profile they could open --
  the SQL mirror of :func:`~arena.services.profile_visibility.can_view_public_profile`
  (active, ``public_profile``, ``ranking_visible``, not age-shielded). Every row
  is re-checked with that predicate as defence in depth.
- An ``ARENA_ADMIN`` draws from every holder, including private, inactive,
  ranking-hidden and shielded accounts, matching the moderation bypass of the
  profile route itself.

Names always go through :func:`resolve_display_identity`, for administrators
too: the modal is a discovery surface, not a moderation tool, and the profile
an administrator opens from it still shows them everything it shows today.

The modal also states which share of active accounts holds the badge. That figure
counts **every** holder for every viewer: it is a single aggregate, never a count
or a list, so it publishes nothing about any one person.

``arena_user_badges`` has no index leading on ``badge``; the filter is a
sequential scan over a table bounded by users x badges. See
``docs/ARENA_BADGES.md`` for the query-plan decision.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from arena.services.profile_visibility import can_view_public_profile
from arena.services.user_visibility_service import resolve_display_identity, shielded_users_clause
from shared.db_schema.arena import arena_user_badges, arena_users
from shared.enumerations import ArenaBadge, ArenaRole

__all__ = ["BADGE_HOLDER_SAMPLE_SIZE", "BadgeHolder", "badge_holder_share", "format_share", "sample_badge_holders"]

BADGE_HOLDER_SAMPLE_SIZE = 200


@dataclass(frozen=True)
class BadgeHolder:
    """One holder as the badge holders modal may render it.

    Attributes:
        user_id: Arena user UUID, used for the profile link and avatar URL.
        display_name: Presentation-safe name (legal name only for opted-in adults).
        avatar_revision: Cache-busting revision of the user's effective avatar.
    """

    user_id: str
    display_name: str
    avatar_revision: int


def _random_order() -> ColumnElement[float]:
    """Return the random ordering expression; module-level so tests can control it.

    Returns:
        ColumnElement[float]: ``random()``, which PostgreSQL and SQLite both provide.
    """
    return func.random()


async def sample_badge_holders(
    session: AsyncSession,
    badge: ArenaBadge,
    viewer_role: ArenaRole,
) -> list[BadgeHolder]:
    """Draw up to :data:`BADGE_HOLDER_SAMPLE_SIZE` random holders of ``badge``.

    Args:
        session: Active async database session.
        badge: The badge whose holders to sample.
        viewer_role: Role of the authenticated viewer; administrators see every holder.

    Returns:
        list[BadgeHolder]: Distinct holders in random order (the ``(user_id, badge)``
        unique constraint rules out duplicates). Empty when no eligible holder exists.
    """
    statement = (
        select(
            arena_users.c.id,
            arena_users.c.nome,
            arena_users.c.username,
            arena_users.c.dta_nascimento,
            arena_users.c.full_name_public,
            arena_users.c.public_profile,
            arena_users.c.ranking_visible,
            arena_users.c.ativo,
            arena_users.c.avatar_revision,
        )
        .join(arena_user_badges, arena_user_badges.c.user_id == arena_users.c.id)
        .where(arena_user_badges.c.badge == badge)
    )
    if viewer_role != ArenaRole.ARENA_ADMIN:
        statement = statement.where(
            arena_users.c.ativo.is_(True),
            arena_users.c.public_profile.is_(True),
            arena_users.c.ranking_visible.is_(True),
            ~shielded_users_clause(arena_users),
        )
    statement = statement.order_by(_random_order()).limit(BADGE_HOLDER_SAMPLE_SIZE)

    holders: list[BadgeHolder] = []
    for row in (await session.execute(statement)).all():
        if not can_view_public_profile(
            ativo=row.ativo,
            public_profile=row.public_profile,
            ranking_visible=row.ranking_visible,
            date_of_birth=row.dta_nascimento,
            viewer_role=viewer_role,
        ):
            continue
        identity = resolve_display_identity(
            user_id=row.id,
            full_name=row.nome,
            username=row.username,
            date_of_birth=row.dta_nascimento,
            full_name_public=row.full_name_public,
            public_profile=row.public_profile,
            ranking_visible=row.ranking_visible,
        )
        holders.append(
            BadgeHolder(user_id=row.id, display_name=identity.display_name, avatar_revision=row.avatar_revision)
        )
    return holders


async def badge_holder_share(session: AsyncSession, badge: ArenaBadge) -> float | None:
    """Return the percentage of active Arena accounts that hold ``badge``.

    The numerator counts every holder, hidden ones included, for every viewer;
    the denominator counts active accounts. A holder whose account is inactive
    still counts, so the ratio is capped at 100.

    Args:
        session: Active async database session.
        badge: The badge to measure.

    Returns:
        float | None: A percentage in ``[0, 100]``, or None when no account is active.
    """
    holders = select(func.count()).select_from(arena_user_badges).where(arena_user_badges.c.badge == badge)
    active = select(func.count()).select_from(arena_users).where(arena_users.c.ativo.is_(True))
    holder_count = int((await session.execute(holders)).scalar_one())
    active_count = int((await session.execute(active)).scalar_one())
    if active_count == 0:
        return None
    return min(100.0, 100.0 * holder_count / active_count)


def format_share(percent: float) -> str:
    """Render a holder share with one decimal, without rounding a holder away.

    Args:
        percent: A percentage in ``[0, 100]``.

    Returns:
        str: ``"12.3%"``; ``"<0.1%"`` for a share that is positive but below 0.05%.
    """
    if 0 < percent < 0.05:
        return "<0.1%"
    return f"{percent:.1f}%"
