#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: every population badge a full pass derived at ``4d31f19a``, in one call.

This is what ``_desired_badges`` computed for these badges on a full pass: the
same events, the same per-family calls, and the effort orchestration's history
load for the category and list badges.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaBadge
from shared.services.arena_badge_writer import BadgeAwards
from tests.shared.badge_oracles.anchors import fetch_full_pass_events, load_user_attempts
from tests.shared.badge_oracles.lists import _load_categories, award_full_clear, award_list_badges, category_awards
from tests.shared.badge_oracles.population_firsts import award_almost_late, award_first_solver, award_first_to_hand_in
from tests.shared.badge_oracles.population_rank import reconcile_clean_code, reconcile_rock_cracker

POPULATION_BADGES = frozenset(
    {
        ArenaBadge.FIRST_SOLVER,
        ArenaBadge.FIRST_TO_HAND_IN,
        ArenaBadge.ALMOST_LATE,
        ArenaBadge.CLEAN_CODE,
        ArenaBadge.ROCK_CRACKER,
        ArenaBadge.LONE_WOLF,
        ArenaBadge.FLAWLESS,
        ArenaBadge.FULL_CLEAR,
        ArenaBadge.EXPLORER,
        ArenaBadge.FULL_HOUSE,
    }
)


async def population_awards(session: AsyncSession, *, now: datetime) -> BadgeAwards:
    """Return the full-pass awards of every population badge."""
    events = await fetch_full_pass_events(session)
    awards: BadgeAwards = {}
    awards |= await award_full_clear(session, events)
    awards |= await award_first_solver(session, events)
    awards |= await award_first_to_hand_in(session, events)
    awards |= await award_almost_late(session, events, now=now, full_reconcile=True)
    awards |= await reconcile_rock_cracker(
        session, full_reconcile=True, affected_problem_ids={event.problem_id for event in events}
    )
    awards |= await reconcile_clean_code(session)
    user_ids = {event.user_id for event in events}
    if user_ids:
        attempts_by_user = await load_user_attempts(session, user_ids)
        categories_of, universe = await _load_categories(session)
        for user_id, attempts in attempts_by_user.items():
            for badge, submission_id in category_awards(attempts, categories_of, universe).items():
                awards[(user_id, badge)] = submission_id
        listed = await award_list_badges(session, attempts_by_user)
        awards |= {key: value for key, value in listed.items() if key[1] in POPULATION_BADGES}
    return awards
