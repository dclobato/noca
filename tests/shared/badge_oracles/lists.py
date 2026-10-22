#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: FULL_CLEAR, the problem-set list badges and the category badges at ``4d31f19a``.

Memberships, sets, links and categories are loaded into Python and joined per
user there; #322 reduced each to its final per-user award in SQL.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_problem_category_map,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problem_solvers,
)
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_data import AcEvent, as_utc
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_class_members_subquery, single_active_arena_judgment_subquery
from tests.shared.badge_oracles.anchors import Attempt, load_first_ac_submissions

Awards = dict[ArenaBadge, str]
_EXPLORER_CATEGORIES = 5


def completing_problem(
    set_ids: Iterable[str], set_problems: Mapping[str, Collection[str]], solved: Mapping[str, datetime]
) -> str | None:
    """Return the problem whose AC completed the user's earliest-completed set.

    This is the single FULL_CLEAR completion selection, shared with FLAWLESS so
    both badges anchor on the same problem. Among the sets the user has fully
    solved -- non-empty, every problem in ``solved`` -- it picks the one completed
    earliest, ties broken by set id, then the problem within it solved last, ties
    broken by problem id.

    Args:
        set_ids: Candidate set ids.
        set_problems: Current problem ids per set id.
        solved: ``solved_at`` per problem id the user has solved.

    Returns:
        The completing problem id, or None when no candidate set is fully solved.
    """
    qualifying = [sid for sid in set_ids if set_problems[sid] and all(p in solved for p in set_problems[sid])]
    if not qualifying:
        return None
    best_set = min(qualifying, key=lambda sid: (max(solved[p] for p in set_problems[sid]), sid))
    return max(set_problems[best_set], key=lambda p: (solved[p], p))


async def award_full_clear(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive FULL_CLEAR for fully-solved problem sets using precomputed membership.

    Batch queries replace the per-submission lookups: problem→sets (with each
    set's class), set→problems, the affected users' active class memberships,
    and their solved problems. Membership is then evaluated in memory for each
    (user, problem) pair in the batch.

    A set counts only for users whose membership in the set's class is
    currently ACTIVE. Set problems are also in the public catalogue, so solving
    them there -- with no membership, or as a member of another class -- does
    not clear a set the user was never assigned. A membership later REMOVED
    revokes the badge on the next full pass.

    The badge is anchored to the AC that finished the set. That is *not* the
    submission in the batch that triggered the evaluation: membership is judged
    against the user's solved set as it stands now, so the qualifying set is
    usually completed by some earlier problem. The anchor is therefore the user's
    first AC on whichever of the set's problems they solved last.

    When several sets qualify it is the one the user completed earliest, chosen
    across every set the batch puts in reach of them rather than per event. Two
    qualifying sets need share no problem, so an answer settled from one event's
    problem could not see the other set at all.

    Every user in the batch is evaluated, holder or not. The result is the
    complete desired FULL_CLEAR state for these users, so skipping the ones who
    already hold it would read as "no longer earned" and revoke them.
    """
    problem_ids = {e.problem_id for e in events}
    user_ids = {e.user_id for e in events}
    if not user_ids:
        return {}
    problem_sets: dict[str, set[str]] = defaultdict(set)
    set_class: dict[str, str] = {}
    for set_id, problem_id, class_id in (
        await session.execute(
            select(
                arena_problem_set_problems.c.problem_set_id,
                arena_problem_set_problems.c.problem_id,
                arena_problem_sets.c.class_id,
            )
            .select_from(
                arena_problem_set_problems.join(
                    arena_problem_sets, arena_problem_sets.c.id == arena_problem_set_problems.c.problem_set_id
                )
            )
            .where(arena_problem_set_problems.c.problem_id.in_(problem_ids))
        )
    ).all():
        problem_sets[problem_id].add(set_id)
        set_class[set_id] = class_id

    active = active_class_members_subquery().subquery()
    user_classes: dict[str, set[str]] = defaultdict(set)
    for class_id, user_id in (
        await session.execute(select(active.c.class_id, active.c.user_id).where(active.c.user_id.in_(user_ids)))
    ).all():
        user_classes[user_id].add(class_id)

    set_ids = {sid for sids in problem_sets.values() for sid in sids}
    set_problems: dict[str, set[str]] = defaultdict(set)
    if set_ids:
        for set_id, problem_id in (
            await session.execute(
                select(arena_problem_set_problems.c.problem_set_id, arena_problem_set_problems.c.problem_id).where(
                    arena_problem_set_problems.c.problem_set_id.in_(set_ids)
                )
            )
        ).all():
            set_problems[set_id].add(problem_id)

    # Solve times, not just membership: the anchor is the last of a set's problems
    # the user solved, which is what completed the set.
    user_solved: dict[str, dict[str, datetime]] = defaultdict(dict)
    for user_id, problem_id, solved_at in (
        await session.execute(
            select(
                arena_problem_solvers.c.user_id,
                arena_problem_solvers.c.problem_id,
                arena_problem_solvers.c.solved_at,
            ).where(arena_problem_solvers.c.user_id.in_(user_ids))
        )
    ).all():
        user_solved[user_id][problem_id] = as_utc(solved_at)

    # Every set the batch puts in reach of a user, gathered before any is chosen.
    # Choosing per event would settle the answer from the first event's problem
    # alone and never see a set that shares no problem with it -- which is the set
    # the user may well have completed first.
    candidate_sets: dict[str, set[str]] = defaultdict(set)
    for event in events:
        classes = user_classes.get(event.user_id, set())
        candidate_sets[event.user_id] |= {
            sid for sid in problem_sets.get(event.problem_id, set()) if set_class[sid] in classes
        }

    completing: dict[str, str] = {}
    for user_id, set_ids_in_reach in candidate_sets.items():
        solved = user_solved.get(user_id, {})
        problem_id = completing_problem(set_ids_in_reach, set_problems, solved)
        if problem_id is not None:
            completing[user_id] = problem_id

    anchors = await load_first_ac_submissions(session, set(completing.items()))
    return {
        (user_id, ArenaBadge.FULL_CLEAR): anchors[(user_id, problem_id)]
        for user_id, problem_id in completing.items()
        if (user_id, problem_id) in anchors
    }


_PHOTO_FINISH_WINDOW = timedelta(minutes=10)
_EARLY_BIRD_WINDOW = timedelta(hours=24)
_CHUNK = 500


@dataclass(frozen=True)
class _SetInfo:
    """A problem set's class, window and current problems."""

    class_id: str
    starts_on: datetime | None
    deadline: datetime | None
    problems: frozenset[str]


def _chunks(values: list[str]) -> list[list[str]]:
    return [values[i : i + _CHUNK] for i in range(0, len(values), _CHUNK)]


async def _active_classes(session: AsyncSession, user_ids: list[str]) -> dict[str, set[str]]:
    """Return each user's currently ACTIVE class ids."""
    members = active_class_members_subquery().subquery()
    result: dict[str, set[str]] = defaultdict(set)
    for chunk in _chunks(user_ids):
        for class_id, user_id in (
            await session.execute(select(members.c.class_id, members.c.user_id).where(members.c.user_id.in_(chunk)))
        ).all():
            result[user_id].add(class_id)
    return result


async def _load_sets(session: AsyncSession, class_ids: set[str]) -> dict[str, _SetInfo]:
    """Return the non-empty problem sets of ``class_ids`` with their current problems."""
    if not class_ids:
        return {}
    meta: dict[str, tuple[str, datetime | None, datetime | None]] = {}
    problems: dict[str, set[str]] = defaultdict(set)
    for chunk in _chunks(sorted(class_ids)):
        for set_id, class_id, starts_on, deadline in (
            await session.execute(
                select(
                    arena_problem_sets.c.id,
                    arena_problem_sets.c.class_id,
                    arena_problem_sets.c.starts_on,
                    arena_problem_sets.c.deadline,
                ).where(arena_problem_sets.c.class_id.in_(chunk))
            )
        ).all():
            meta[set_id] = (
                class_id,
                as_utc(starts_on) if starts_on else None,
                as_utc(deadline) if deadline else None,
            )
    for chunk in _chunks(sorted(meta)):
        for set_id, problem_id in (
            await session.execute(
                select(arena_problem_set_problems.c.problem_set_id, arena_problem_set_problems.c.problem_id).where(
                    arena_problem_set_problems.c.problem_set_id.in_(chunk)
                )
            )
        ).all():
            problems[set_id].add(problem_id)
    return {
        set_id: _SetInfo(class_id, starts_on, deadline, frozenset(problems[set_id]))
        for set_id, (class_id, starts_on, deadline) in meta.items()
        if problems[set_id]
    }


def _window_awards(attempts: list[Attempt], sets: dict[str, _SetInfo], classes: set[str]) -> dict[ArenaBadge, str]:
    """Derive PHOTO_FINISH and EARLY_BIRD from ACs submitted through eligible sets."""
    awards: dict[ArenaBadge, str] = {}
    for attempt in attempts:
        info = sets.get(attempt.problem_set_id or "")
        if not attempt.is_ac or info is None or info.class_id not in classes or attempt.problem_id not in info.problems:
            continue
        at, start, end = attempt.created_at, info.starts_on, info.deadline
        if end is not None and end - _PHOTO_FINISH_WINDOW < at < end and (start is None or at >= start):
            awards.setdefault(ArenaBadge.PHOTO_FINISH, attempt.submission_id)
        if start is not None and start <= at < start + _EARLY_BIRD_WINDOW and (end is None or at <= end):
            awards.setdefault(ArenaBadge.EARLY_BIRD, attempt.submission_id)
    return awards


def _flawless_anchor(
    attempts: list[Attempt], sets: dict[str, _SetInfo], classes: set[str], solved: dict[str, datetime]
) -> str | None:
    """Return the FLAWLESS anchor using the FULL_CLEAR completion selection.

    Every attempt of the user on a set's current problems must be AC, whichever
    set or the catalogue it was submitted through; a pending or failed attempt
    disqualifies the set until it becomes AC. Among the qualifying sets,
    :func:`completing_problem` picks the problem exactly as FULL_CLEAR does, and
    the anchor is the user's first AC on it.
    """
    by_problem: dict[str, list[Attempt]] = defaultdict(list)
    for attempt in attempts:
        by_problem[attempt.problem_id].append(attempt)
    flawless = {
        set_id: info.problems
        for set_id, info in sets.items()
        if info.class_id in classes
        and all(by_problem.get(p) and all(t.is_ac for t in by_problem[p]) for p in info.problems)
    }
    problem_id = completing_problem(flawless, flawless, solved)
    if problem_id is None:
        return None
    return next(t.submission_id for t in by_problem[problem_id] if t.is_ac)


async def _solved_at(session: AsyncSession, user_id: str) -> dict[str, datetime]:
    """Return ``solved_at`` per solved problem, as FULL_CLEAR reads it."""
    return {
        problem_id: as_utc(solved_at)
        for problem_id, solved_at in (
            await session.execute(
                select(arena_problem_solvers.c.problem_id, arena_problem_solvers.c.solved_at).where(
                    arena_problem_solvers.c.user_id == user_id
                )
            )
        ).all()
    }


async def award_list_badges(session: AsyncSession, attempts_by_user: dict[str, list[Attempt]]) -> BadgeAwards:
    """Derive PHOTO_FINISH, EARLY_BIRD, LONE_WOLF and FLAWLESS for the given users."""
    user_ids = sorted(attempts_by_user)
    classes_of = await _active_classes(session, user_ids)
    sets = await _load_sets(session, {c for classes in classes_of.values() for c in classes})
    if not sets:
        return {}
    awards: BadgeAwards = {}
    for user_id in user_ids:
        attempts, classes = attempts_by_user[user_id], classes_of.get(user_id, set())
        for badge, submission_id in _window_awards(attempts, sets, classes).items():
            awards[(user_id, badge)] = submission_id
        anchor = _flawless_anchor(attempts, sets, classes, await _solved_at(session, user_id))
        if anchor is not None:
            awards[(user_id, ArenaBadge.FLAWLESS)] = anchor
    awards |= await _lone_wolf(session, attempts_by_user, classes_of, sets)
    return awards


async def _lone_wolf(
    session: AsyncSession,
    attempts_by_user: dict[str, list[Attempt]],
    classes_of: dict[str, set[str]],
    sets: dict[str, _SetInfo],
) -> BadgeAwards:
    """Derive LONE_WOLF: the only active member with a set-linked AC on a set problem."""
    wanted = sorted(
        {
            a.problem_set_id
            for attempts in attempts_by_user.values()
            for a in attempts
            if a.is_ac and a.problem_set_id in sets
        }
    )
    if not wanted:
        return {}
    classes = sorted({sets[set_id].class_id for set_id in wanted})
    members = active_class_members_subquery().subquery()
    class_members: dict[str, set[str]] = defaultdict(set)
    for chunk in _chunks(classes):
        for class_id, user_id in (
            await session.execute(select(members.c.class_id, members.c.user_id).where(members.c.class_id.in_(chunk)))
        ).all():
            class_members[class_id].add(user_id)
    solvers: dict[tuple[str, str], set[str]] = defaultdict(set)
    for chunk in _chunks(wanted):
        scope = select(_submissions.c.id).where(_submissions.c.problem_set_id.in_(chunk))
        judgment = single_active_arena_judgment_subquery(scope)
        for set_id, problem_id, user_id in (
            await session.execute(
                select(_submissions.c.problem_set_id, _submissions.c.problem_id, _submissions.c.user_id)
                .select_from(_submissions.join(judgment, judgment.c.submission_id == _submissions.c.id))
                .where(
                    _submissions.c.problem_set_id.in_(chunk),
                    judgment.c.status == JudgmentStatus.DONE.value,
                    judgment.c.final_verdict == Verdict.AC.value,
                )
            )
        ).all():
            owner = sets[set_id]
            if problem_id in owner.problems and user_id in class_members[owner.class_id]:
                solvers[(set_id, problem_id)].add(user_id)
    awards: BadgeAwards = {}
    for user_id, attempts in attempts_by_user.items():
        for attempt in attempts:
            info = sets.get(attempt.problem_set_id or "")
            if not attempt.is_ac or info is None or info.class_id not in classes_of.get(user_id, set()):
                continue
            if attempt.problem_id in info.problems and solvers[(attempt.problem_set_id or "", attempt.problem_id)] == {
                user_id
            }:
                awards[(user_id, ArenaBadge.LONE_WOLF)] = attempt.submission_id
                break
    return awards


async def _load_categories(session: AsyncSession) -> tuple[dict[str, set[str]], set[str]]:
    """Return current categories per problem and the set of non-empty categories."""
    categories_of: dict[str, set[str]] = defaultdict(set)
    for problem_id, category_id in (
        await session.execute(select(arena_problem_category_map.c.problem_id, arena_problem_category_map.c.category_id))
    ).all():
        categories_of[problem_id].add(category_id)
    return dict(categories_of), {c for cats in categories_of.values() for c in cats}


def category_awards(attempts: list[Attempt], categories_of: dict[str, set[str]], universe: set[str]) -> Awards:
    """Derive EXPLORER and FULL_HOUSE from the current category taxonomy.

    Args:
        attempts: The user's attempts in canonical order.
        categories_of: Current category ids per problem id.
        universe: Currently non-empty category ids.

    Returns:
        EXPLORER anchored to the first AC reaching 5 covered categories, and
        FULL_HOUSE to the first AC covering the whole non-empty universe. An
        empty universe awards no FULL_HOUSE.
    """
    awards: Awards = {}
    covered: set[str] = set()
    for attempt in attempts:
        if not attempt.is_ac:
            continue
        covered |= categories_of.get(attempt.problem_id, set())
        if ArenaBadge.EXPLORER not in awards and len(covered) >= _EXPLORER_CATEGORIES:
            awards[ArenaBadge.EXPLORER] = attempt.submission_id
        if ArenaBadge.FULL_HOUSE not in awards and universe and universe <= covered:
            awards[ArenaBadge.FULL_HOUSE] = attempt.submission_id
        if len(awards) == 2:
            break
    return awards
