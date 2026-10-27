#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PostgreSQL full pass's page history read, reached through the page's own keys (#322).

The general read (``arena_badge_history``) filters submissions by
``user_id IN (<page>)`` and joins each submission back to the aggregate of its
newest judgment. Both leave the access path to the planner, and at scale it scans
both whole tables for every page: it misjudges the page's size, and a scan looks
cheaper than many index probes. The page then costs what the table costs.

This form starts from the page instead and makes each step a lookup:

* the page's users are a row source, ``unnest`` of the page's ids;
* each user's submissions come from a ``LATERAL`` subquery on ``user_id``,
  fenced by ``OFFSET 0`` so it is not pulled up into a join the planner may
  turn into a scan;
* each submission's judgments come from a ``LATERAL`` subquery on
  ``submission_id``: the non-superseded ones at its newest ``created_at``, all
  ties kept (``FETCH FIRST 1 ROWS WITH TIES``). A submission without one keeps
  one row with null judgment columns (``LEFT JOIN ... ON true``).

It returns exactly the general read's rows, columns and order. That the access
paths are really page-restricted is not assumed from this SQL: it is proved per
page by the benchmark's ``explain-pages``, on the plans PostgreSQL actually runs.
SQLite has no ``LATERAL``, and the standalone reader keeps the general read.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, and_, bindparam, cast, func, literal_column, select, true
from sqlalchemy.dialects.postgresql import ARRAY

from shared.db_schema.arena import arena_problem_set_problems as _links
from shared.db_schema.arena import arena_problem_sets as _sets
from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_users as _users
from shared.enumerations import JudgmentStatus
from shared.services.arena_badge_population_sources import pass_members
from shared.services.arena_badge_read_ranges import ReadUnit

__all__ = ["interval_history_select", "page_history_select", "unit_history_select"]


def page_history_select(user_ids: Collection[str]) -> Any:
    """Return the page's history rows in ``(user, created_at, submission, judgment)`` order.

    Args:
        user_ids: The page's users, bound as one array parameter.

    Returns:
        A select with the general read's columns, for the full pass on PostgreSQL,
        where ``badge_pass_members`` is staged.
    """
    ids = bindparam("page_user_ids", list(user_ids), type_=ARRAY(String))
    page = func.unnest(cast(ids, ARRAY(String))).table_valued("user_id").render_derived(name="page_users")
    submissions = (
        _submission_columns()
        .where(_submissions.c.user_id == page.c.user_id)
        # Ordered as the stream is: ``(user_id, created_at)`` supplies ``created_at``, and only ties sort on id.
        .order_by(_submissions.c.created_at, _submissions.c.id)
        .offset(literal_column("0"))  # a fence, rendered literally: keeps the per-user lookup
        .lateral("page_submissions")
    )
    return _history_rows(page.join(submissions, true()), submissions)


def interval_history_select(user_id: str, lo: datetime | None, hi: datetime | None) -> Any:
    """Return one heavy user's history rows with ``lo <= created_at < hi``, in stream order.

    The statement has the page read's shape for a one-user page -- ``unnest`` of
    the bound user, then the submissions ``LATERAL`` -- with the interval inside
    the lookup, so the plan proves the user the same way.

    Args:
        user_id: The user, bound as a one-element array.
        lo: Inclusive lower bound, ``None`` for none.
        hi: Exclusive upper bound, ``None`` for none.

    Returns:
        A select with the general read's columns and order, restricted to the interval.
    """
    timestamp = DateTime(timezone=True)
    ids = bindparam("range_user_ids", [user_id], type_=ARRAY(String))
    page = func.unnest(cast(ids, ARRAY(String))).table_valued("user_id").render_derived(name="page_users")
    lower = func.coalesce(cast(bindparam("range_lo", lo, type_=timestamp), timestamp), _INFINITY["-"])
    upper = func.coalesce(cast(bindparam("range_hi", hi, type_=timestamp), timestamp), _INFINITY["+"])
    submissions = (
        _submission_columns()
        .where(
            _submissions.c.user_id == page.c.user_id,
            _submissions.c.created_at >= lower,
            _submissions.c.created_at < upper,
        )
        .order_by(_submissions.c.created_at, _submissions.c.id)
        .offset(literal_column("0"))  # the same fence as the page read
        .lateral("page_submissions")
    )
    return _history_rows(page.join(submissions, true()), submissions)


def unit_history_select(unit: ReadUnit) -> Any:
    """Return the statement that reads ``unit``: the page read for light users, the interval read for a heavy one."""
    if unit.kind == "light":
        return page_history_select(unit.user_ids)
    return interval_history_select(unit.user_ids[0], unit.lo, unit.hi)


_INFINITY = {
    "-": cast(literal_column("'-infinity'"), DateTime(timezone=True)),
    "+": cast(literal_column("'infinity'"), DateTime(timezone=True)),
}


def _submission_columns() -> Any:
    return select(
        _submissions.c.id,
        _submissions.c.user_id,
        _submissions.c.problem_id,
        _submissions.c.problem_set_id,
        _submissions.c.language_id,
        _submissions.c.created_at,
    )


def _history_rows(source: Any, submissions: Any) -> Any:
    """Return the general read's columns over ``source``, whose submissions are ``submissions``."""
    judgments = (
        select(
            _judgments.c.id,
            _judgments.c.status,
            _judgments.c.final_verdict,
            _judgments.c.finished_at,
            _judgments.c.max_wall_time_ms,
            _judgments.c.max_memory_kb,
        )
        .where(
            _judgments.c.submission_id == submissions.c.id,
            _judgments.c.status != JudgmentStatus.SUPERSEDED.value,
        )
        .order_by(_judgments.c.created_at.desc())
        .fetch(1, with_ties=True)
        .lateral("page_judgments")
    )
    return (
        select(
            submissions.c.user_id,
            submissions.c.id,
            submissions.c.problem_id,
            submissions.c.problem_set_id,
            submissions.c.language_id,
            submissions.c.created_at,
            _users.c.country_code,
            _users.c.subdivision_code,
            judgments.c.id.label("judgment_id"),
            judgments.c.status,
            judgments.c.final_verdict,
            judgments.c.finished_at,
            judgments.c.max_wall_time_ms,
            judgments.c.max_memory_kb,
            _sets.c.starts_on,
            _sets.c.deadline,
            _links.c.problem_id.label("linked"),
            pass_members.c.user_id.label("member"),
        )
        .select_from(
            source.join(_users, _users.c.id == submissions.c.user_id)
            .outerjoin(judgments, true())
            .outerjoin(_sets, _sets.c.id == submissions.c.problem_set_id)
            .outerjoin(
                _links,
                and_(
                    _links.c.problem_set_id == submissions.c.problem_set_id,
                    _links.c.problem_id == submissions.c.problem_id,
                ),
            )
            .outerjoin(
                pass_members,
                and_(pass_members.c.class_id == _sets.c.class_id, pass_members.c.user_id == submissions.c.user_id),
            )
        )
        .order_by(submissions.c.user_id, submissions.c.created_at, submissions.c.id, judgments.c.id)
    )
