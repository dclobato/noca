#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Catalogue-style Arena badge rules.

These rules award badges from per-problem and per-(user, problem) aggregate
facts such as language variety and first solves.

Each badge is anchored to the submission that earned it. FIRST_SOLVER reads
``arena_problem_solvers``, which stores only ``solved_at``, so it resolves the
anchor with :func:`load_first_ac_submissions`; the language badges identify the
AC that first reached each distinct-language threshold.

Both rules return the badges they derive rather than writing them; a first solve
whose ACs have all gone away resolves to no anchor and therefore to no badge.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_solvers, arena_problems
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_data import (
    AcEvent,
    ac_join,
    as_utc,
    chunked,
    fits_one_chunk,
    load_first_ac_submissions,
    user_submissions,
)
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_arena_judgment_subquery

_LANGUAGE_THRESHOLDS: tuple[tuple[int, ArenaBadge], ...] = (
    (3, ArenaBadge.LANGUAGES_3),
    (5, ArenaBadge.LANGUAGES_5),
    (10, ArenaBadge.LANGUAGES_10),
)


class LanguageRule:
    """The distinct-language tiers of one user, fed their Accepted rows in canonical order.

    Each badge is anchored to the AC that first brought a pair's distinct-language
    count up to the threshold; a user who crosses a threshold on two problems keeps
    the earlier crossing. Only pairs with an event count, and whether a pair has
    one is known only once the user's history is read, so every pair's crossings
    are kept until :meth:`awards` names the event pairs.
    """

    def __init__(self) -> None:
        """Start with no rows seen."""
        self._order = 0
        self._languages: dict[str, set[str]] = defaultdict(set)
        self._crossings: dict[str, dict[ArenaBadge, tuple[int, str]]] = defaultdict(dict)

    def feed(self, problem_id: str, language_id: str, submission_id: str) -> None:
        """Take one Accepted row of the problem."""
        self._order += 1
        languages = self._languages[problem_id]
        languages.add(language_id)
        for threshold, badge in _LANGUAGE_THRESHOLDS:
            if len(languages) == threshold:
                self._crossings[problem_id].setdefault(badge, (self._order, submission_id))

    def awards(self, user_id: str, event_problems: Collection[str]) -> BadgeAwards:
        """Return the tiers crossed on the user's event pairs, earliest crossing first."""
        earliest: dict[ArenaBadge, tuple[int, str]] = {}
        for problem_id in event_problems:
            for badge, crossing in self._crossings.get(problem_id, {}).items():
                if badge not in earliest or crossing < earliest[badge]:
                    earliest[badge] = crossing
        return {(user_id, badge): submission_id for badge, (_, submission_id) in earliest.items()}


async def award_languages(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive the distinct-language badges for affected ``(user, problem)`` pairs.

    The submissions are walked in ``(created_at, id)`` order rather than counted
    in SQL, so each badge can be anchored to the AC that first brought the pair's
    distinct-language count up to the threshold (:class:`LanguageRule`).
    """
    pairs = {(e.user_id, e.problem_id) for e in events}
    if not pairs:
        return {}

    # Users go in chunks, and the problem list narrows each chunk only while it
    # fits one; a user's rows all fall in one chunk, in canonical order (#322).
    problem_ids = sorted({problem_id for _, problem_id in pairs})
    rules: dict[str, LanguageRule] = defaultdict(LanguageRule)
    for chunk in chunked(sorted({user_id for user_id, _ in pairs})):
        criteria = [_submissions.c.user_id.in_(chunk)]
        if fits_one_chunk(problem_ids):
            criteria.append(_submissions.c.problem_id.in_(problem_ids))
        active = active_arena_judgment_subquery(user_submissions(chunk))
        rows = (
            await session.execute(
                select(
                    _submissions.c.user_id,
                    _submissions.c.problem_id,
                    _submissions.c.language_id,
                    _submissions.c.id,
                )
                .select_from(ac_join(active))
                .where(*criteria)
                .order_by(_submissions.c.created_at, _submissions.c.id)
            )
        ).all()
        for row in rows:
            rules[row.user_id].feed(row.problem_id, row.language_id, row.id)
    event_problems: dict[str, set[str]] = defaultdict(set)
    for user_id, problem_id in pairs:
        event_problems[user_id].add(problem_id)
    awards: BadgeAwards = {}
    for user_id, rule in rules.items():
        awards |= rule.awards(user_id, event_problems[user_id])
    return awards


async def award_first_solver(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive FIRST_SOLVER for each affected problem's earliest non-owner solver.

    Eligibility is gated by problem ownership, not role: any user (regardless of
    role) who is the first to solve a problem they do not own earns the badge.
    The problem owner is excluded because their own AC solutions (e.g. while
    authoring or testing) are not eligible.

    A user can be the first solver of several problems, and the badge row can
    name only one submission. The canonical anchor is the earliest of those
    first solves, by ``(solved_at, problem_id)``, so it re-derives identically
    every pass.
    """
    problem_ids = {e.problem_id for e in events}
    if not problem_ids:
        return {}

    rows = (
        await session.execute(
            select(
                arena_problem_solvers.c.problem_id,
                arena_problem_solvers.c.user_id,
                arena_problem_solvers.c.solved_at,
            )
            .select_from(
                arena_problem_solvers.join(arena_problems, arena_problems.c.id == arena_problem_solvers.c.problem_id)
            )
            .where(
                arena_problem_solvers.c.problem_id.in_(problem_ids),
                arena_problem_solvers.c.user_id != arena_problems.c.owner_id,
            )
            .order_by(
                arena_problem_solvers.c.problem_id,
                arena_problem_solvers.c.solved_at,
                arena_problem_solvers.c.user_id,
            )
        )
    ).all()

    winners: list[tuple[str, str, datetime]] = []
    seen: set[str] = set()
    for row in rows:
        if row.problem_id in seen:
            continue
        seen.add(row.problem_id)
        winners.append((row.user_id, row.problem_id, as_utc(row.solved_at)))

    anchors = await load_first_ac_submissions(session, {(user_id, problem_id) for user_id, problem_id, _ in winners})
    earliest: dict[str, tuple[datetime, str]] = {}
    for user_id, problem_id, solved_at in winners:
        if (user_id, problem_id) not in anchors:
            continue
        key = (solved_at, problem_id)
        if user_id not in earliest or key < earliest[user_id]:
            earliest[user_id] = key
    return {
        (user_id, ArenaBadge.FIRST_SOLVER): anchors[(user_id, problem_id)]
        for user_id, (_, problem_id) in earliest.items()
    }
