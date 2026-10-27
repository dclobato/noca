#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Bounded history reads for the PostgreSQL full pass: staged ranges and read units (#322).

A page's history read looks up each user's submissions by ``user_id``. For a
user with a very large history that one lookup is unbounded: PostgreSQL reads
every index entry of the user, and at scale its bitmap goes lossy. So a heavy
user -- one with more than :data:`READ_RANGE_ROWS` submissions -- is read in
half-open ``created_at`` intervals ``[lo, hi)`` instead, fixed before any read.

Staging (:func:`stage_read_ranges`) stores, per heavy user, the start of every
interval after the first. A user's ``n`` submissions, ranked by ``(created_at,
id)``, are cut into ``ceil(n / READ_RANGE_ROWS)`` balanced rank groups, and a
start is the ``created_at`` of each group's first rank (:func:`read_ranges_select`). A user with starts
``lo_1 < ... < lo_n`` is read as ``[-inf, lo_1)``, ``[lo_1, lo_2)``, ...,
``[lo_n, +inf)``, an open end being ``None``. Every instant lies in exactly one
interval, and the submissions sharing a ``created_at`` lie in the same one.

The intervals partition the time axis, so they decide only how large each read
is, never which rows it returns: missing or stale ranges -- a user turned heavy
after staging, submissions added since -- still read every row exactly once.
:data:`READ_RANGE_ROWS` is **not** a hard bound either: an interval also holds
the ties at its first instant, and if more submissions than that share one
instant, they are all in one interval. That the bounded reads keep their access
paths is proved per read unit by the benchmark's ``explain-pages``, never assumed.

:func:`read_units` splits a page into the reads the pass runs, in stream order:
a *light* unit is a run of consecutive users without ranges, read whole by user;
a *heavy* unit is one interval of one heavy user. The ranges are fetched in
keyset batches of :data:`RANGE_BATCH`, each fully fetched before a unit it
covers is read, so no metadata cursor is open while a unit's is, and memory is
bounded by one batch.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Column, DateTime, Index, MetaData, String, Table, bindparam, func, insert, select, text, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_datetime import as_utc
from shared.db_schema.arena import arena_submissions as _submissions
from shared.services.arena_badge_temporary import TemporaryLifetime, create_temporary, drop_temporary

__all__ = [
    "RANGE_BATCH",
    "READ_RANGE_ROWS",
    "ReadUnit",
    "drop_read_ranges",
    "pass_read_ranges",
    "read_ranges_select",
    "read_units",
    "stage_read_ranges",
]

READ_RANGE_ROWS = 20_000
"""Target submissions per interval of a heavy user; a measured setting, not a guarantee (see the module)."""

RANGE_BATCH = 1000
"""Range starts fetched per metadata query."""

pass_read_ranges = Table(
    "badge_pass_read_ranges",
    MetaData(),
    Column("user_id", String, nullable=False),
    Column("lo", DateTime(timezone=True), nullable=False),
    prefixes=["TEMPORARY"],
)
_INDEX = Index("ix_badge_pass_read_ranges", pass_read_ranges.c.user_id, pass_read_ranges.c.lo)


@dataclass(frozen=True)
class ReadUnit:
    """One history read of a page, in stream order.

    Attributes:
        ordinal: Position of the unit in its page, from 0.
        kind: ``light`` (whole users) or ``heavy`` (one interval of one user).
        user_ids: The unit's users; exactly one for a heavy unit.
        lo: A heavy unit's inclusive lower bound, ``None`` when open.
        hi: A heavy unit's exclusive upper bound, ``None`` when open.
    """

    ordinal: int
    kind: Literal["light", "heavy"]
    user_ids: tuple[str, ...]
    lo: datetime | None = None
    hi: datetime | None = None

    @property
    def key(self) -> tuple[Any, ...]:
        """Return the unit's identity: ordinal, kind, users and bounds."""
        bounds = tuple(None if at is None else as_utc(at).isoformat() for at in (self.lo, self.hi))
        return (self.ordinal, self.kind, self.user_ids, *bounds)


def read_ranges_select(rows: int | None = None) -> Any:
    """Return the ``(user_id, lo)`` interval starts of every user with more than ``rows`` submissions.

    A heavy user's ``n`` submissions, ranked ``rn = 1..n`` by ``(created_at, id)``,
    are cut into ``m = ceil(n / rows)`` balanced rank groups: rank ``rn`` is in
    group ``((rn - 1) * m) DIV n``, so every group has ``floor(n / m)`` or
    ``ceil(n / m)`` ranks, never more than ``rows``. A rank whose group differs
    from the previous rank's starts a group, and its ``created_at`` is a start.
    Starts at one instant are coalesced, so submissions sharing a ``created_at``
    are never split: ties before a start move into the interval it begins.

    Args:
        rows: Target submissions per interval; defaults to :data:`READ_RANGE_ROWS`.
    """
    per = rows if rows is not None else READ_RANGE_ROWS
    total = func.count().label("n")
    heavy = (
        select(_submissions.c.user_id, total)
        .group_by(_submissions.c.user_id)
        .having(func.count() > per)
        .subquery("heavy")
    )
    number = func.row_number().over(
        partition_by=_submissions.c.user_id, order_by=(_submissions.c.created_at, _submissions.c.id)
    )
    ranked = (
        select(
            _submissions.c.user_id,
            _submissions.c.created_at,
            number.label("rn"),
            heavy.c.n,
            ((heavy.c.n + (per - 1)) // per).label("m"),  # ceil(n / per), in integers
        )
        .join(heavy, heavy.c.user_id == _submissions.c.user_id)
        .subquery("ranked")
    )
    group = ((ranked.c.rn - 1) * ranked.c.m) // ranked.c.n
    previous = ((ranked.c.rn - 2) * ranked.c.m) // ranked.c.n
    return (
        select(ranked.c.user_id, ranked.c.created_at.label("lo"))
        .where(ranked.c.rn > 1, group != previous)
        .distinct()  # starts at one instant are one start: ties stay together
    )


async def stage_read_ranges(
    session: AsyncSession, *, lifetime: TemporaryLifetime = TemporaryLifetime.TRANSACTION
) -> None:
    """Create, fill and analyze the pass's interval starts (PostgreSQL only), with ``lifetime``."""
    await drop_read_ranges(session)
    await create_temporary(session, pass_read_ranges, (_INDEX,), lifetime=lifetime)
    await session.execute(insert(pass_read_ranges).from_select(["user_id", "lo"], read_ranges_select()))
    await session.execute(text(f"ANALYZE {pass_read_ranges.name}"))


async def drop_read_ranges(session: AsyncSession) -> None:
    """Drop the pass's interval starts, if this session has them."""
    await drop_temporary(session, pass_read_ranges)


async def _range_starts(session: AsyncSession, user_ids: Sequence[str]) -> AsyncGenerator[tuple[str, datetime]]:
    """Yield the page's interval starts in ``(user_id, lo)`` order, :data:`RANGE_BATCH` per fully fetched query."""
    table = pass_read_ranges
    page = bindparam("range_page_user_ids", list(user_ids), type_=ARRAY(String))
    batch = RANGE_BATCH
    after: tuple[str, datetime] | None = None
    number = 0
    while True:
        statement = select(table.c.user_id, table.c.lo).where(table.c.user_id == func.any(page))
        if after is not None:
            last = (
                bindparam("range_after_user_id", after[0], type_=String),
                bindparam("range_after_lo", after[1], type_=DateTime(timezone=True)),
            )
            statement = statement.where(tuple_(table.c.user_id, table.c.lo) > tuple_(*last))
        statement = statement.order_by(table.c.user_id, table.c.lo).limit(batch)
        rows = (await session.execute(statement.execution_options(badge_history_metadata=number))).all()
        number += 1
        for user_id, lo in rows:
            yield user_id, lo
        if len(rows) < batch:
            return
        after = (rows[-1][0], rows[-1][1])


async def read_units(session: AsyncSession, user_ids: Sequence[str]) -> AsyncGenerator[ReadUnit]:
    """Yield the page's read units in stream order.

    The page's users come in the database's order, as the pass pages them; the
    ranges are matched to them by equality only, never by comparing ids here.

    Raises:
        RuntimeError: When a fetched range was never matched -- the two orders
            disagree -- so a heavy user would have been read unbounded.
    """
    async with aclosing(_range_starts(session, user_ids)) as starts:
        pending = await anext(starts, None)
        ordinal = 0
        run: list[str] = []
        for user_id in user_ids:
            if pending is None or pending[0] != user_id:
                run.append(user_id)
                continue
            if run:
                yield ReadUnit(ordinal, "light", tuple(run))
                ordinal, run = ordinal + 1, []
            lo: datetime | None = None
            while pending is not None and pending[0] == user_id:
                yield ReadUnit(ordinal, "heavy", (user_id,), lo, pending[1])
                ordinal, lo = ordinal + 1, pending[1]
                pending = await anext(starts, None)
            yield ReadUnit(ordinal, "heavy", (user_id,), lo, None)
            ordinal += 1
        if run:
            yield ReadUnit(ordinal, "light", tuple(run))
        if pending is not None:
            raise RuntimeError(f"read range of {pending[0]!r} does not follow the page's user order")
