#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem-set and class badge rules: PHOTO_FINISH, EARLY_BIRD, LONE_WOLF, FLAWLESS.

All four require the user to be an ACTIVE member of the set's class *now*, using
the same resolver as FULL_CLEAR, and ignore empty sets. PHOTO_FINISH, EARLY_BIRD
and LONE_WOLF additionally need an AC submitted through the set for a problem
that still belongs to it. Times compare the submission's ``created_at``, never
the judgment time.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_problem_set_problems, arena_problem_sets, arena_problem_solvers
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_attempts import Attempt
from shared.services.arena_badge_data import as_utc
from shared.services.arena_badge_rules import completing_problem
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_class_members_subquery, single_active_arena_judgment_subquery

__all__ = ["WindowRule", "award_list_badges"]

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


class WindowRule:
    """PHOTO_FINISH and EARLY_BIRD from ACs submitted through an eligible set.

    Fed each attempt with its set's ``(starts_on, deadline)`` when the attempt is
    eligible -- submitted through a non-empty set of a class the user is ACTIVE in,
    on a problem still in that set -- and ``None`` otherwise. Times compare the
    submission's ``created_at``.
    """

    def __init__(self) -> None:
        """Start with nothing earned."""
        self._awards: dict[ArenaBadge, str] = {}

    def feed(self, attempt: Attempt, window: tuple[datetime | None, datetime | None] | None) -> None:
        """Grant what an eligible AC's place in its set window earns."""
        if not attempt.is_ac or window is None:
            return
        at, (start, end) = attempt.created_at, window
        if end is not None and end - _PHOTO_FINISH_WINDOW < at < end and (start is None or at >= start):
            self._awards.setdefault(ArenaBadge.PHOTO_FINISH, attempt.submission_id)
        if start is not None and start <= at < start + _EARLY_BIRD_WINDOW and (end is None or at <= end):
            self._awards.setdefault(ArenaBadge.EARLY_BIRD, attempt.submission_id)

    def awards(self) -> dict[ArenaBadge, str]:
        """Return the window badges earned."""
        return dict(self._awards)


def _window_awards(attempts: list[Attempt], sets: dict[str, _SetInfo], classes: set[str]) -> dict[ArenaBadge, str]:
    """Derive PHOTO_FINISH and EARLY_BIRD from ACs submitted through eligible sets."""
    rule = WindowRule()
    for attempt in attempts:
        info = sets.get(attempt.problem_set_id or "")
        eligible = info is not None and info.class_id in classes and attempt.problem_id in info.problems
        rule.feed(attempt, (info.starts_on, info.deadline) if info is not None and eligible else None)
    return rule.awards()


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


async def _solved_at(session: AsyncSession, user_ids: list[str]) -> dict[str, dict[str, datetime]]:
    """Return ``solved_at`` per solved problem for each user, as FULL_CLEAR reads it.

    One query per chunk of users rather than one per user (#322).
    """
    result: dict[str, dict[str, datetime]] = defaultdict(dict)
    for chunk in _chunks(user_ids):
        for user_id, problem_id, solved_at in (
            await session.execute(
                select(
                    arena_problem_solvers.c.user_id,
                    arena_problem_solvers.c.problem_id,
                    arena_problem_solvers.c.solved_at,
                ).where(arena_problem_solvers.c.user_id.in_(chunk))
            )
        ).all():
            result[user_id][problem_id] = as_utc(solved_at)
    return result


async def award_list_badges(
    session: AsyncSession, attempts_by_user: dict[str, list[Attempt]], *, with_population: bool = True
) -> BadgeAwards:
    """Derive PHOTO_FINISH, EARLY_BIRD, LONE_WOLF and FLAWLESS for the given users.

    Args:
        session: Active async session.
        attempts_by_user: Each evaluated user's complete history.
        with_population: Whether to derive LONE_WOLF and FLAWLESS too. A full
            pass derives them in SQL (``arena_badge_population``) and passes
            ``False``.

    Returns:
        The badges these users currently earn.
    """
    user_ids = sorted(attempts_by_user)
    classes_of = await _active_classes(session, user_ids)
    sets = await _load_sets(session, {c for classes in classes_of.values() for c in classes})
    if not sets:
        return {}
    awards: BadgeAwards = {}
    for user_id in user_ids:
        for badge, submission_id in _window_awards(
            attempts_by_user[user_id], sets, classes_of.get(user_id, set())
        ).items():
            awards[(user_id, badge)] = submission_id
    if not with_population:
        return awards
    # FLAWLESS needs an active class, so only those users' solve times are read.
    solved_of = await _solved_at(session, [user_id for user_id in user_ids if classes_of.get(user_id)])
    for user_id in user_ids:
        attempts, classes = attempts_by_user[user_id], classes_of.get(user_id, set())
        anchor = _flawless_anchor(attempts, sets, classes, solved_of.get(user_id, {}))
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
