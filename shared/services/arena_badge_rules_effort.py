#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Orchestrate the effort badge families over each user's complete history.

One history load per pass feeds every family: local-time, adjacency, diversity,
window and count rules (``arena_badge_rules_effort_low`` / ``_medium``), the
category rules, and the problem-set rules (``arena_badge_rules_lists``).

On an incremental pass only the users with a new AC are evaluated. Each rule
reads the user's *whole* history, so it can grant but never wrongly revokes; the
full pass evaluates every user with an AC and so owns revocation.
"""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_category_map
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_attempts import load_user_attempts
from shared.services.arena_badge_data import AcEvent
from shared.services.arena_badge_rules_effort_low import (
    local_time_awards,
    marathon_awards,
    never_surrender_awards,
    polyglot_awards,
    problem_count_awards,
    syntax_slayer_awards,
)
from shared.services.arena_badge_rules_effort_medium import category_awards, comeback_awards, hat_trick_awards
from shared.services.arena_badge_rules_lists import award_list_badges
from shared.services.arena_badge_writer import BadgeAwards

__all__ = ["award_effort_badges"]


async def _load_categories(session: AsyncSession) -> tuple[dict[str, set[str]], set[str]]:
    """Return current categories per problem and the set of non-empty categories."""
    categories_of: dict[str, set[str]] = defaultdict(set)
    for problem_id, category_id in (
        await session.execute(select(arena_problem_category_map.c.problem_id, arena_problem_category_map.c.category_id))
    ).all():
        categories_of[problem_id].add(category_id)
    return dict(categories_of), {c for cats in categories_of.values() for c in cats}


async def award_effort_badges(
    session: AsyncSession, events: list[AcEvent], *, with_population: bool = True
) -> BadgeAwards:
    """Derive every low- and medium-effort badge for the users in ``events``.

    Args:
        session: Active async session.
        events: The pass's AC events; their users are evaluated.
        with_population: Whether to derive the population badges among them
            (EXPLORER, FULL_HOUSE, LONE_WOLF, FLAWLESS). A full pass derives
            those in SQL (``arena_badge_population``) and passes ``False``.

    Returns:
        The badges these users currently earn.
    """
    user_ids = {event.user_id for event in events}
    if not user_ids:
        return {}
    attempts_by_user = await load_user_attempts(session, user_ids)
    categories_of, universe = await _load_categories(session) if with_population else ({}, set())
    awards: BadgeAwards = {}
    for user_id, attempts in attempts_by_user.items():
        per_user: dict[ArenaBadge, str] = {}
        for rule in (
            local_time_awards,
            syntax_slayer_awards,
            never_surrender_awards,
            polyglot_awards,
            marathon_awards,
            problem_count_awards,
            hat_trick_awards,
            comeback_awards,
        ):
            per_user |= rule(attempts)
        if with_population:
            per_user |= category_awards(attempts, categories_of, universe)
        for badge, submission_id in per_user.items():
            awards[(user_id, badge)] = submission_id
    awards |= await award_list_badges(session, attempts_by_user, with_population=with_population)
    return awards
