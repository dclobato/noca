#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Full-pass FIRST_SOLVER, ROCK_CRACKER and CLEAN_CODE as single SQL statements (#322).

Each function returns a ``SELECT`` of ``(user_id, badge, submission_id)`` that
ranks the whole population in the database, so no solver, solve, or Accepted row
crosses into Python. The selections are exactly those of ``award_first_solver``
and ``reconcile_rock_cracker``, which the incremental pass keeps using, and of the
Python CLEAN_CODE ranking they replace (frozen in ``tests/shared/badge_oracles``):

* FIRST_SOLVER: per problem with an event, the first non-owner solver by
  ``(solved_at, user_id)``; a winner with no live AC drops the problem rather
  than passing it to the next solver; per user, the earliest
  ``(solved_at, problem_id)`` of the problems they won.
* ROCK_CRACKER: per user, the first qualifying solve by
  ``(solved_at, problem_id, user_id)``, chosen *before* the anchor is looked up,
  so a first solve without a live AC means no badge.
* CLEAN_CODE: a problem with at least 20 distinct solvers ranks each user's best
  time and best memory over every Accepted row. A user qualifies when, on both
  axes, the users at or below their value fit in the band ``floor(N / 20)`` of
  the ``N`` users measured on that axis; ``rank * 20 <= N`` states that without
  division. The representative is the minimum ``(wall, memory, created_at, id)``
  over the qualifier's rows carrying both metrics, across qualifying problems.

CLEAN_CODE records a rank, which moves as faster solvers arrive, so it is
re-derived from all Accepted history on every full pass and never awarded
incrementally. The band is floored so it never exceeds 5%, and a tied block
wider than the band qualifies nobody, which keeps quantized memory readings from
sweeping in half the field. Both axes must qualify: either alone is cheap to hit
by accident. A qualifier with no row carrying both metrics has no representative
and therefore no badge.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, and_, func, select
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_problem_solvers as _solvers
from shared.db_schema.arena import arena_problems as _problems
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_population_sources import badge_column, code_point, event_rows, pass_ac, pass_anchor
from shared.services.arena_badge_rules_rock_cracker import (
    _ROCK_CRACKER_RATE_DENOMINATOR,
    _attempted_users_by_problem,
    _solved_users_by_problem,
)
from shared.services.arena_query_helpers import counts_toward_problem_rating

__all__ = ["clean_code_population", "first_solver_population", "rock_cracker_population"]

_CLEAN_CODE_MIN_SOLVERS = 20
_CLEAN_CODE_BAND_DIVISOR = 20  # floor(0.05 * N) == N // 20 for every N


def _anchored(ranked: Subquery, badge: ArenaBadge) -> Select[Any]:
    """Join each user's chosen ``(user_id, problem_id)`` to its first live AC."""
    anchor = pass_anchor
    return select(ranked.c.user_id, badge_column(badge), anchor.c.submission_id).select_from(
        ranked.join(anchor, and_(anchor.c.user_id == ranked.c.user_id, anchor.c.problem_id == ranked.c.problem_id))
    )


def first_solver_population(dialect: str) -> Select[Any]:
    """Return every FIRST_SOLVER holder of a full pass with their anchor."""
    events = event_rows()
    ranked = (
        select(
            _solvers.c.problem_id,
            _solvers.c.user_id,
            _solvers.c.solved_at,
            func.row_number()
            .over(partition_by=_solvers.c.problem_id, order_by=(_solvers.c.solved_at, _solvers.c.user_id))
            .label("place"),
        )
        .select_from(_solvers.join(_problems, _problems.c.id == _solvers.c.problem_id))
        .where(
            _solvers.c.user_id != _problems.c.owner_id,
            select(events.c.problem_id).where(events.c.problem_id == _solvers.c.problem_id).exists(),
        )
        .subquery()
    )
    anchor = pass_anchor
    won = (
        select(
            ranked.c.user_id,
            anchor.c.submission_id,
            func.row_number()
            .over(
                partition_by=ranked.c.user_id,
                order_by=(ranked.c.solved_at, code_point(ranked.c.problem_id, dialect)),
            )
            .label("pick"),
        )
        .select_from(
            ranked.join(anchor, and_(anchor.c.user_id == ranked.c.user_id, anchor.c.problem_id == ranked.c.problem_id))
        )
        .where(ranked.c.place == 1)
        .subquery()
    )
    return select(won.c.user_id, badge_column(ArenaBadge.FIRST_SOLVER), won.c.submission_id).where(won.c.pick == 1)


def rock_cracker_population() -> Select[Any]:
    """Return every ROCK_CRACKER holder of a full pass with their anchor."""
    attempts = _attempted_users_by_problem(None)
    solves = _solved_users_by_problem(None)
    ranked = (
        select(
            _solvers.c.user_id,
            _solvers.c.problem_id,
            func.row_number()
            .over(
                partition_by=_solvers.c.user_id,
                order_by=(_solvers.c.solved_at, _solvers.c.problem_id, _solvers.c.user_id),
            )
            .label("place"),
        )
        .select_from(
            _solvers.join(_problems, _problems.c.id == _solvers.c.problem_id)
            .join(attempts, attempts.c.problem_id == _solvers.c.problem_id)
            .join(solves, solves.c.problem_id == _solvers.c.problem_id)
        )
        .where(
            counts_toward_problem_rating(_solvers.c.user_id, _problems.c.owner_id),
            solves.c.solved_users * _ROCK_CRACKER_RATE_DENOMINATOR < attempts.c.attempted_users,
        )
        .subquery()
    )
    first = select(ranked.c.user_id, ranked.c.problem_id).where(ranked.c.place == 1).subquery()
    return _anchored(first, ArenaBadge.ROCK_CRACKER)


def _accepted_metrics() -> Subquery:
    """Return every staged ``ac_join`` row with its wall time and memory, ties included."""
    return select(
        pass_ac.c.problem_id,
        pass_ac.c.user_id,
        pass_ac.c.submission_id,
        pass_ac.c.created_at,
        pass_ac.c.wall,
        pass_ac.c.memory,
    ).subquery()


def _clean_code_qualifiers() -> Subquery:
    """Return the ``(problem_id, user_id)`` pairs inside both top-5% bands."""
    rows = _accepted_metrics()
    best = (
        select(
            rows.c.problem_id,
            rows.c.user_id,
            func.min(rows.c.wall).label("best_time"),
            func.min(rows.c.memory).label("best_memory"),
        )
        .group_by(rows.c.problem_id, rows.c.user_id)
        .subquery()
    )
    per_problem = best.c.problem_id
    # count(column) skips NULLs, so an unmeasured user is neither ranked nor counted,
    # whichever end of the order the dialect puts NULLs at.
    ranked = select(
        best.c.problem_id,
        best.c.user_id,
        best.c.best_time,
        best.c.best_memory,
        func.count().over(partition_by=per_problem).label("solvers"),
        func.count(best.c.best_time).over(partition_by=per_problem).label("timed"),
        func.count(best.c.best_time).over(partition_by=per_problem, order_by=best.c.best_time).label("time_rank"),
        func.count(best.c.best_memory).over(partition_by=per_problem).label("measured"),
        func.count(best.c.best_memory).over(partition_by=per_problem, order_by=best.c.best_memory).label("memory_rank"),
    ).subquery()
    return (
        select(ranked.c.problem_id, ranked.c.user_id)
        .where(
            ranked.c.solvers >= _CLEAN_CODE_MIN_SOLVERS,
            ranked.c.best_time.isnot(None),
            ranked.c.time_rank * _CLEAN_CODE_BAND_DIVISOR <= ranked.c.timed,
            ranked.c.best_memory.isnot(None),
            ranked.c.memory_rank * _CLEAN_CODE_BAND_DIVISOR <= ranked.c.measured,
        )
        .subquery()
    )


def clean_code_population(dialect: str) -> Select[Any]:
    """Return every CLEAN_CODE holder of a full pass with their representative."""
    rows = _accepted_metrics()
    qualifiers = _clean_code_qualifiers()
    candidates = (
        select(
            rows.c.user_id,
            rows.c.submission_id,
            func.row_number()
            .over(
                partition_by=rows.c.user_id,
                order_by=(rows.c.wall, rows.c.memory, rows.c.created_at, code_point(rows.c.submission_id, dialect)),
            )
            .label("pick"),
        )
        .select_from(
            rows.join(
                qualifiers, and_(qualifiers.c.problem_id == rows.c.problem_id, qualifiers.c.user_id == rows.c.user_id)
            )
        )
        .where(rows.c.wall.isnot(None), rows.c.memory.isnot(None))
        .subquery()
    )
    return select(candidates.c.user_id, badge_column(ArenaBadge.CLEAN_CODE), candidates.c.submission_id).where(
        candidates.c.pick == 1
    )
