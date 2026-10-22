#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Full-pass FIRST_TO_HAND_IN, ALMOST_LATE and LONE_WOLF as single SQL statements (#322).

Each function returns a ``SELECT`` of ``(user_id, badge, submission_id)``. The
selections are those of ``award_first_to_hand_in``, ``award_almost_late`` and
``_lone_wolf``, which the incremental pass keeps using:

* FIRST_TO_HAND_IN ranks, per ``(set, problem)`` pair that an event names and
  ``arena_problem_set_problems`` maps, the set-linked ``ac_join`` rows of active
  members of the set's class, earliest first; per user the earliest winning
  ``(created_at, id)``.
* ALMOST_LATE ranks every mapped pair of a set whose deadline is set and has
  passed -- no event gate on the full pass -- keeping rows submitted at or before
  the deadline, latest first; per user the earliest winning ``(created_at, id)``.
* LONE_WOLF: a ``(set, problem)`` pair is solved alone when exactly one active
  member of the set's class has a set-linked submission whose single active
  judgment is a DONE Accepted on a problem still in the set. Each user with an
  event holds the badge on their earliest such submission on a pair they solved
  alone, which is the first attempt ``_lone_wolf`` stops at.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, func, select
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_problem_set_problems as _links
from shared.db_schema.arena import arena_problem_sets as _sets
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_population_sources import (
    badge_column,
    code_point,
    event_rows,
    has_event,
    pass_ac,
    pass_accepted,
    pass_members,
)

__all__ = ["almost_late_population", "first_to_hand_in_population", "lone_wolf_population"]


def _set_ac_rows() -> Subquery:
    """Return active members' set-linked ``ac_join`` rows (``_load_set_ac_rows``)."""
    members = pass_members
    return (
        select(
            pass_ac.c.problem_set_id,
            pass_ac.c.problem_id,
            pass_ac.c.user_id,
            pass_ac.c.submission_id,
            pass_ac.c.created_at,
            _sets.c.deadline,
        )
        .select_from(
            pass_ac.join(_sets, _sets.c.id == pass_ac.c.problem_set_id).join(
                members, and_(members.c.class_id == _sets.c.class_id, members.c.user_id == pass_ac.c.user_id)
            )
        )
        .subquery()
    )


def _is_mapped(rows: Subquery) -> Any:
    """Return whether the row's ``(set, problem)`` pair is declared in the set."""
    return (
        select(_links.c.problem_id)
        .where(_links.c.problem_set_id == rows.c.problem_set_id, _links.c.problem_id == rows.c.problem_id)
        .exists()
    )


def _earliest_win(winners: Subquery, badge: ArenaBadge, dialect: str) -> Select[Any]:
    """Keep each user's earliest winning submission, by ``(created_at, id)``."""
    picked = select(
        winners.c.user_id,
        winners.c.submission_id,
        func.row_number()
        .over(
            partition_by=winners.c.user_id,
            order_by=(winners.c.created_at, code_point(winners.c.submission_id, dialect)),
        )
        .label("pick"),
    ).subquery()
    return select(picked.c.user_id, badge_column(badge), picked.c.submission_id).where(picked.c.pick == 1)


def first_to_hand_in_population(dialect: str) -> Select[Any]:
    """Return every FIRST_TO_HAND_IN holder of a full pass."""
    rows = _set_ac_rows()
    events = event_rows()
    named = (
        select(events.c.problem_set_id)
        .where(events.c.problem_set_id == rows.c.problem_set_id, events.c.problem_id == rows.c.problem_id)
        .exists()
    )
    ranked = (
        select(
            rows.c.user_id,
            rows.c.submission_id,
            rows.c.created_at,
            func.row_number()
            .over(
                partition_by=(rows.c.problem_set_id, rows.c.problem_id),
                order_by=(rows.c.created_at, rows.c.submission_id),
            )
            .label("place"),
        )
        .where(named, _is_mapped(rows))
        .subquery()
    )
    winners = select(ranked.c.user_id, ranked.c.submission_id, ranked.c.created_at).where(ranked.c.place == 1)
    return _earliest_win(winners.subquery(), ArenaBadge.FIRST_TO_HAND_IN, dialect)


def almost_late_population(dialect: str, *, now: datetime) -> Select[Any]:
    """Return every ALMOST_LATE holder of a full pass evaluated at ``now``."""
    rows = _set_ac_rows()
    ranked = (
        select(
            rows.c.user_id,
            rows.c.submission_id,
            rows.c.created_at,
            func.row_number()
            .over(
                partition_by=(rows.c.problem_set_id, rows.c.problem_id),
                order_by=(rows.c.created_at.desc(), code_point(rows.c.submission_id, dialect).desc()),
            )
            .label("place"),
        )
        .where(
            rows.c.deadline.isnot(None),
            rows.c.deadline <= now,
            rows.c.created_at <= rows.c.deadline,
            _is_mapped(rows),
        )
        .subquery()
    )
    winners = select(ranked.c.user_id, ranked.c.submission_id, ranked.c.created_at).where(ranked.c.place == 1)
    return _earliest_win(winners.subquery(), ArenaBadge.ALMOST_LATE, dialect)


def _set_solutions() -> Subquery:
    """Return active members' set-linked single-active ACs on problems still in the set."""
    accepted, members = pass_accepted, pass_members
    return (
        select(
            accepted.c.problem_set_id,
            accepted.c.problem_id,
            accepted.c.user_id,
            accepted.c.submission_id,
            accepted.c.created_at,
        )
        .select_from(
            accepted.join(_sets, _sets.c.id == accepted.c.problem_set_id)
            .join(
                _links,
                and_(
                    _links.c.problem_set_id == accepted.c.problem_set_id, _links.c.problem_id == accepted.c.problem_id
                ),
            )
            .join(members, and_(members.c.class_id == _sets.c.class_id, members.c.user_id == accepted.c.user_id))
        )
        .subquery()
    )


def lone_wolf_population() -> Select[Any]:
    """Return every LONE_WOLF holder of a full pass."""
    solutions = _set_solutions()
    alone = (
        select(solutions.c.problem_set_id, solutions.c.problem_id)
        .group_by(solutions.c.problem_set_id, solutions.c.problem_id)
        .having(func.count(func.distinct(solutions.c.user_id)) == 1)
        .subquery()
    )
    mine = _set_solutions()
    ranked = (
        select(
            mine.c.user_id,
            mine.c.submission_id,
            func.row_number()
            .over(partition_by=mine.c.user_id, order_by=(mine.c.created_at, mine.c.submission_id))
            .label("pick"),
        )
        .select_from(
            mine.join(
                alone, and_(alone.c.problem_set_id == mine.c.problem_set_id, alone.c.problem_id == mine.c.problem_id)
            )
        )
        .where(has_event(mine.c.user_id))
        .subquery()
    )
    return select(ranked.c.user_id, badge_column(ArenaBadge.LONE_WOLF), ranked.c.submission_id).where(
        ranked.c.pick == 1
    )
