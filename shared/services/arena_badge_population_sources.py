#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The inputs the full-pass population rules share, staged once per pass (#322).

Each population rule in ``arena_badge_population_rank``, ``_sets`` and ``_lists``
is one ``SELECT`` over the tables staged here, which reproduce the selections
the Python rules used:

* ``badge_pass_ac``: every ``ac_join`` row -- each submission's newest
  non-superseded judgments, DONE and AC, tied rows twice -- with its set,
  ``finished_at`` and metrics. The full pass's **events** are its rows with a
  ``finished_at`` (``fetch_ac_events``); rules keep that event scope as an
  ``EXISTS``, while the rows they rank keep no ``finished_at`` filter.
* ``badge_pass_event_users``: the users with at least one event, the users a
  full pass evaluates.
* ``badge_pass_anchor``: per ``(user, problem)`` the earliest ``ac_join``
  submission by ``(created_at, id)`` (``load_first_ac_submissions``).
* ``badge_pass_accepted``: the submissions whose single active judgment is a
  DONE Accepted (``Attempt.is_ac`` of ``load_user_attempts``, ``_lone_wolf``).
* ``badge_pass_members``: the currently ACTIVE class memberships.

Staging is what keeps the plans sane. Joined back on ``max(created_at)``, the
active-judgment selection is estimated at a handful of rows whatever the corpus
size, and PostgreSQL then nests loops that re-run whole window subqueries per
outer row. Each staged table is analyzed after it is filled, so every rule is
planned against real row counts. The tables are temporary with the pass's
lifetime, like ``badge_pass_population``: dropped before staging and at the end,
``ON COMMIT DROP`` on PostgreSQL, rolled back with the transaction on both
dialects. They are not schema, so they need no migration or autovacuum tuning.

Where a Python rule compared ids as ``str`` -- a ``min``/``max`` over
``(created_at, id)`` tuples -- the SQL orders by :func:`code_point`, which is
byte order on PostgreSQL and SQLite's default ``BINARY`` order, both the same
as Python's for these ids. Where the Python rule took the first row of a
``SELECT … ORDER BY``, the SQL keeps the database's own collation.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    Column,
    ColumnElement,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    and_,
    func,
    insert,
    literal,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_data import ac_join
from shared.services.arena_query_helpers import (
    active_arena_judgment_subquery,
    active_class_members_subquery,
    single_active_arena_judgment_subquery,
)

__all__ = [
    "badge_column",
    "code_point",
    "create_temporary",
    "drop_pass_sources",
    "drop_temporary",
    "event_rows",
    "has_event",
    "pass_ac",
    "pass_accepted",
    "pass_anchor",
    "pass_members",
    "stage_pass_sources",
]

_metadata = MetaData()


def _temporary(name: str, *columns: Column[Any]) -> Table:
    return Table(name, _metadata, *columns, prefixes=["TEMPORARY"])


def _id(name: str, **kwargs: Any) -> Column[str]:
    return Column(name, String, nullable=kwargs.pop("nullable", False), **kwargs)


pass_ac = _temporary(
    "badge_pass_ac",
    _id("user_id"),
    _id("problem_id"),
    _id("problem_set_id", nullable=True),
    _id("submission_id"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("wall", Integer),
    Column("memory", Integer),
)
pass_event_users = _temporary("badge_pass_event_users", _id("user_id", primary_key=True))
pass_anchor = _temporary(
    "badge_pass_anchor", _id("user_id", primary_key=True), _id("problem_id", primary_key=True), _id("submission_id")
)
pass_accepted = _temporary(
    "badge_pass_accepted",
    _id("user_id"),
    _id("problem_id"),
    _id("problem_set_id", nullable=True),
    _id("submission_id", primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
pass_members = _temporary("badge_pass_members", _id("class_id", primary_key=True), _id("user_id", primary_key=True))

_INDEXES = (
    Index("ix_badge_pass_ac_pair", pass_ac.c.user_id, pass_ac.c.problem_id),
    Index("ix_badge_pass_ac_set", pass_ac.c.problem_set_id, pass_ac.c.problem_id),
    Index("ix_badge_pass_accepted_pair", pass_accepted.c.user_id, pass_accepted.c.problem_id),
    Index("ix_badge_pass_accepted_set", pass_accepted.c.problem_set_id, pass_accepted.c.problem_id),
)
_STAGED = (pass_ac, pass_event_users, pass_anchor, pass_accepted, pass_members)


def code_point(column: ColumnElement[Any], dialect: str) -> ColumnElement[Any]:
    """Return ``column`` ordered by code point, as Python compares ``str``."""
    return column.collate("C") if dialect == "postgresql" else column


def badge_column(badge: ArenaBadge) -> ColumnElement[str]:
    """Return the badge value as the ``badge`` output column."""
    return literal(badge.value, String).label("badge")


def event_rows() -> Subquery:
    """Return the full pass's AC events: the staged ``ac_join`` rows with a ``finished_at``."""
    return (
        select(pass_ac.c.user_id, pass_ac.c.problem_id, pass_ac.c.problem_set_id)
        .where(pass_ac.c.finished_at.isnot(None))
        .subquery()
    )


def has_event(user_id: ColumnElement[Any]) -> ColumnElement[bool]:
    """Return whether the user has at least one event, the users a full pass evaluates."""
    return select(pass_event_users.c.user_id).where(pass_event_users.c.user_id == user_id).exists()


async def create_temporary(session: AsyncSession, table: Table, indexes: tuple[Index, ...] = ()) -> None:
    """Create ``table`` as a temporary table for this pass, with ``indexes``."""
    dialect = session.get_bind().dialect
    ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
    if dialect.name == "postgresql":
        ddl += " ON COMMIT DROP"
    await session.execute(text(ddl))
    if dialect.name != "postgresql":
        return  # SQLite runs the suite's small worlds; the indexes matter at scale
    for index in indexes:
        await session.execute(text(str(CreateIndex(index).compile(dialect=dialect))))


async def drop_temporary(session: AsyncSession, table: Table) -> None:
    """Drop ``table`` from the session's temporary schema, if it exists.

    The name is qualified with the temporary schema, so the statement can never
    reach a permanent table of the same name.
    """
    schema = "pg_temp" if session.get_bind().dialect.name == "postgresql" else "temp"
    await session.execute(text(f"DROP TABLE IF EXISTS {schema}.{table.name}"))


async def stage_pass_sources(session: AsyncSession) -> None:
    """Create and fill the staged inputs, then analyze them on PostgreSQL."""
    for table in _STAGED:
        await drop_temporary(session, table)
        await create_temporary(session, table, tuple(i for i in _INDEXES if i.table is table))
    active = active_arena_judgment_subquery()
    await session.execute(
        insert(pass_ac).from_select(
            [c.name for c in pass_ac.c],
            select(
                _submissions.c.user_id,
                _submissions.c.problem_id,
                _submissions.c.problem_set_id,
                _submissions.c.id,
                _submissions.c.created_at,
                _judgments.c.finished_at,
                _judgments.c.max_wall_time_ms,
                _judgments.c.max_memory_kb,
            ).select_from(ac_join(active)),
        )
    )
    await session.execute(
        insert(pass_event_users).from_select(
            ["user_id"], select(pass_ac.c.user_id).where(pass_ac.c.finished_at.isnot(None)).distinct()
        )
    )
    ranked = select(
        pass_ac.c.user_id,
        pass_ac.c.problem_id,
        pass_ac.c.submission_id,
        func.row_number()
        .over(
            partition_by=(pass_ac.c.user_id, pass_ac.c.problem_id),
            order_by=(pass_ac.c.created_at, pass_ac.c.submission_id),
        )
        .label("place"),
    ).subquery()
    await session.execute(
        insert(pass_anchor).from_select(
            ["user_id", "problem_id", "submission_id"],
            select(ranked.c.user_id, ranked.c.problem_id, ranked.c.submission_id).where(ranked.c.place == 1),
        )
    )
    judgment = single_active_arena_judgment_subquery()
    await session.execute(
        insert(pass_accepted).from_select(
            [c.name for c in pass_accepted.c],
            select(
                _submissions.c.user_id,
                _submissions.c.problem_id,
                _submissions.c.problem_set_id,
                _submissions.c.id,
                _submissions.c.created_at,
            ).select_from(
                _submissions.join(
                    judgment,
                    and_(
                        judgment.c.submission_id == _submissions.c.id,
                        judgment.c.status == JudgmentStatus.DONE.value,
                        judgment.c.final_verdict == Verdict.AC.value,
                    ),
                )
            ),
        )
    )
    members = active_class_members_subquery().subquery()
    await session.execute(
        insert(pass_members).from_select(
            ["class_id", "user_id"], select(members.c.class_id, members.c.user_id).distinct()
        )
    )
    if session.get_bind().dialect.name == "postgresql":
        for table in _STAGED:
            await session.execute(text(f"ANALYZE {table.name}"))


async def drop_pass_sources(session: AsyncSession) -> None:
    """Drop every staged input of the pass."""
    for table in _STAGED:
        await drop_temporary(session, table)
