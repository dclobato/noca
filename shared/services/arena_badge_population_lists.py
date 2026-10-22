#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Full-pass FULL_CLEAR, FLAWLESS, EXPLORER and FULL_HOUSE as single SQL statements (#322).

Sets, links and categories are joined in the database and each statement yields
only final ``(user_id, badge, submission_id)`` rows, so the rows that reach
Python are bounded by users × badges however many sets or categories a user
touches. Only users with an event are evaluated, as on the Python path:

* FULL_CLEAR: a set is a candidate for a user who is an ACTIVE member of its
  class and has an event on one of its problems; it qualifies when every
  current problem of the set is in the user's ``arena_problem_solvers``. The
  ``completing_problem`` selection follows: the set completed earliest, by
  ``(max solved_at, set_id)``, then its problem solved last, by
  ``(solved_at, problem_id)``, anchored to the user's first live AC on it.
* FLAWLESS: the same selection over the sets of the user's ACTIVE classes in
  which every current problem has at least one attempt by the user and all of
  them are Accepted on their single active judgment, anchored to the user's
  first such attempt on the completing problem.
* EXPLORER and FULL_HOUSE order the categories by the user's first
  single-active Accepted submission covering each. EXPLORER is the fifth
  category's; FULL_HOUSE the last one's when the user covers every non-empty
  category.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, and_, case, func, literal, select
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_problem_category_map as _categories
from shared.db_schema.arena import arena_problem_set_problems as _links
from shared.db_schema.arena import arena_problem_sets as _sets
from shared.db_schema.arena import arena_problem_solvers as _solvers
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge
from shared.services.arena_badge_population_sources import (
    badge_column,
    code_point,
    event_rows,
    has_event,
    pass_accepted,
    pass_anchor,
    pass_members,
)

__all__ = ["category_population", "flawless_population", "full_clear_population"]

_EXPLORER_CATEGORIES = 5


def _member_sets() -> Subquery:
    """Return each ``(user_id, set_id)`` of an evaluated user ACTIVE in the set's class."""
    members = pass_members
    return (
        select(members.c.user_id, _sets.c.id.label("set_id"))
        .select_from(members.join(_sets, _sets.c.class_id == members.c.class_id))
        .where(has_event(members.c.user_id))
        .distinct()
        .subquery()
    )


def _completing(candidates: Subquery, dialect: str, *, name: str, clean: Subquery | None = None) -> Subquery:
    """Apply the ``completing_problem`` selection to candidate ``(user_id, set_id)`` pairs.

    A set qualifies when every current problem of it is solved and, given
    ``clean``, is one of the user's clean problems too (FLAWLESS). ``clean`` is
    joined rather than tested per link: a correlated test runs once per link,
    which a heavily linked class (110,000 links on ``many_links``) turns into
    minutes. The links are a CTE named ``name``, read twice and computed once.

    Returns:
        Subquery with one ``(user_id, problem_id)`` per user.
    """
    joined = candidates.join(_links, _links.c.problem_set_id == candidates.c.set_id).outerjoin(
        _solvers,
        and_(_solvers.c.user_id == candidates.c.user_id, _solvers.c.problem_id == _links.c.problem_id),
    )
    ready: Any = literal(1)
    if clean is not None:
        joined = joined.outerjoin(
            clean, and_(clean.c.user_id == candidates.c.user_id, clean.c.problem_id == _links.c.problem_id)
        )
        ready = case((clean.c.user_id.isnot(None), 1), else_=0)
    links = (
        select(
            candidates.c.user_id,
            candidates.c.set_id,
            _links.c.problem_id,
            _solvers.c.solved_at,
            ready.label("ready"),
        )
        .select_from(joined)
        .cte(name)
    )
    complete = (
        select(
            links.c.user_id,
            links.c.set_id,
            func.row_number()
            .over(
                partition_by=links.c.user_id,
                order_by=(func.max(links.c.solved_at), code_point(links.c.set_id, dialect)),
            )
            .label("pick"),
        )
        .group_by(links.c.user_id, links.c.set_id)
        .having(func.count() == func.count(links.c.solved_at), func.count() == func.sum(links.c.ready))
        .subquery()
    )
    last = (
        select(
            links.c.user_id,
            links.c.problem_id,
            func.row_number()
            .over(
                partition_by=links.c.user_id,
                order_by=(links.c.solved_at.desc(), code_point(links.c.problem_id, dialect).desc()),
            )
            .label("place"),
        )
        .select_from(
            links.join(
                complete,
                and_(complete.c.user_id == links.c.user_id, complete.c.set_id == links.c.set_id, complete.c.pick == 1),
            )
        )
        .subquery()
    )
    return select(last.c.user_id, last.c.problem_id).where(last.c.place == 1).subquery()


def full_clear_population(dialect: str) -> Select[Any]:
    """Return every FULL_CLEAR holder of a full pass with their anchor."""
    members = _member_sets()
    events = event_rows()
    touched = (
        select(events.c.problem_id)
        .select_from(events.join(_links, _links.c.problem_id == events.c.problem_id))
        .where(events.c.user_id == members.c.user_id, _links.c.problem_set_id == members.c.set_id)
        .exists()
    )
    candidates = select(members.c.user_id, members.c.set_id).where(touched).subquery()
    completing = _completing(candidates, dialect, name="full_clear_links")
    anchor = pass_anchor
    return select(completing.c.user_id, badge_column(ArenaBadge.FULL_CLEAR), anchor.c.submission_id).select_from(
        completing.join(
            anchor, and_(anchor.c.user_id == completing.c.user_id, anchor.c.problem_id == completing.c.problem_id)
        )
    )


def _clean_problems() -> Subquery:
    """Return each evaluated user's problems on which every attempt is a single-active DONE AC."""
    return (
        select(_submissions.c.user_id, _submissions.c.problem_id)
        .select_from(_submissions.outerjoin(pass_accepted, pass_accepted.c.submission_id == _submissions.c.id))
        .where(has_event(_submissions.c.user_id))
        .group_by(_submissions.c.user_id, _submissions.c.problem_id)
        .having(func.count() == func.count(pass_accepted.c.submission_id))
        .subquery()
    )


def flawless_population(dialect: str) -> Select[Any]:
    """Return every FLAWLESS holder of a full pass with their anchor."""
    candidates = _member_sets()
    completing = _completing(candidates, dialect, name="flawless_links", clean=_clean_problems())
    accepted = pass_accepted
    first = (
        select(
            accepted.c.user_id,
            accepted.c.submission_id,
            func.row_number()
            .over(
                partition_by=(accepted.c.user_id, accepted.c.problem_id),
                order_by=(accepted.c.created_at, accepted.c.submission_id),
            )
            .label("place"),
        )
        .select_from(
            accepted.join(
                completing,
                and_(completing.c.user_id == accepted.c.user_id, completing.c.problem_id == accepted.c.problem_id),
            )
        )
        .subquery()
    )
    return select(first.c.user_id, badge_column(ArenaBadge.FLAWLESS), first.c.submission_id).where(first.c.place == 1)


def category_population(badge: ArenaBadge) -> Select[Any]:
    """Return every EXPLORER or FULL_HOUSE holder of a full pass with their anchor."""
    accepted = select(pass_accepted).where(has_event(pass_accepted.c.user_id)).subquery()
    covering = (
        select(
            accepted.c.user_id,
            _categories.c.category_id,
            accepted.c.submission_id,
            accepted.c.created_at,
            func.row_number()
            .over(
                partition_by=(accepted.c.user_id, _categories.c.category_id),
                order_by=(accepted.c.created_at, accepted.c.submission_id),
            )
            .label("first"),
        )
        .select_from(accepted.join(_categories, _categories.c.problem_id == accepted.c.problem_id))
        .subquery()
    )
    ordered = (
        select(
            covering.c.user_id,
            covering.c.submission_id,
            func.row_number()
            .over(partition_by=covering.c.user_id, order_by=(covering.c.created_at, covering.c.submission_id))
            .label("nth"),
            func.count().over(partition_by=covering.c.user_id).label("covered"),
        )
        .where(covering.c.first == 1)
        .subquery()
    )
    if badge is ArenaBadge.EXPLORER:
        reached = ordered.c.nth == _EXPLORER_CATEGORIES
    else:
        universe = select(func.count(func.distinct(_categories.c.category_id))).scalar_subquery()
        reached = and_(ordered.c.covered == universe, ordered.c.nth == ordered.c.covered)
    return select(ordered.c.user_id, badge_column(badge), ordered.c.submission_id).where(reached)
