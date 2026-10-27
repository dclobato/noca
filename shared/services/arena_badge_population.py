#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Population badges of a full pass, derived in SQL into a per-pass temporary table (#322).

A population badge ranks or joins far more rows than it awards: a problem's whole
solver list, every Accepted row with its metrics, every set a class links. On a
full pass each of these rules is one ``INSERT INTO badge_pass_population SELECT
…`` that does the ranking in the database, so only the final ``(user_id, badge,
submission_id)`` rows -- at most one per user and badge -- are ever read back.

The rules read inputs staged once per pass by ``arena_badge_population_sources``.
The result table and those inputs are temporary and live for one invocation:
:func:`build_pass_population` drops any leftover and creates them, and
:func:`drop_pass_population` removes them at the end of the pass. PostgreSQL
also declares them ``ON COMMIT DROP``; on both dialects the DDL rolls back with
the transaction. Two full passes in one transaction therefore never read each
other's rows. A temporary table is not schema, so it needs no migration and no
autovacuum tuning.

The incremental pass does not use this module; it keeps the Python rules, which
derive the same badges from the subset of history it looks at.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from sqlalchemy import Column, MetaData, Select, String, Table, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ArenaBadge
from shared.services.arena_badge_population_lists import (
    category_population,
    flawless_population,
    full_clear_population,
)
from shared.services.arena_badge_population_rank import (
    clean_code_population,
    first_solver_population,
    rock_cracker_population,
)
from shared.services.arena_badge_population_sets import (
    almost_late_population,
    first_to_hand_in_population,
    lone_wolf_population,
)
from shared.services.arena_badge_population_sources import (
    create_temporary,
    drop_pass_sources,
    drop_temporary,
    stage_pass_sources,
)
from shared.services.arena_badge_temporary import TemporaryLifetime
from shared.services.arena_badge_writer import BadgeAwards

__all__ = ["POPULATION_BADGES", "build_pass_population", "drop_pass_population", "read_pass_population"]

POPULATION_BADGES: frozenset[ArenaBadge] = frozenset(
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

_USER_CHUNK = 1000

badge_pass_population = Table(
    "badge_pass_population",
    MetaData(),
    Column("user_id", String, primary_key=True),
    Column("badge", String, primary_key=True),
    Column("submission_id", String, nullable=False),
    prefixes=["TEMPORARY"],
)


def _dialect(session: AsyncSession) -> str:
    """Return the SQL dialect name backing the session."""
    return str(session.get_bind().dialect.name)


def _rules(dialect: str, now: datetime) -> list[Select[Any]]:
    """Return one ``SELECT (user_id, badge, submission_id)`` per population badge."""
    return [
        first_solver_population(dialect),
        rock_cracker_population(),
        clean_code_population(dialect),
        first_to_hand_in_population(dialect),
        almost_late_population(dialect, now=now),
        lone_wolf_population(),
        full_clear_population(dialect),
        flawless_population(dialect),
        category_population(ArenaBadge.EXPLORER),
        category_population(ArenaBadge.FULL_HOUSE),
    ]


async def build_pass_population(
    session: AsyncSession, *, now: datetime, lifetime: TemporaryLifetime = TemporaryLifetime.TRANSACTION
) -> None:
    """Create the pass table and fill it with every population badge of a full pass.

    The primary key ``(user_id, badge)`` holds each rule to one row per user,
    so a rule that ever produced two would fail the pass rather than award an
    arbitrary one.

    Args:
        session: Active async session; the caller owns the transaction.
        now: The pass's current time, which decides which deadlines have passed.
        lifetime: How long the staged tables and the pass table outlive the
            transaction that builds them; ``SESSION`` for a pass that commits pages.
    """
    dialect = _dialect(session)
    await drop_pass_population(session)
    await stage_pass_sources(session, lifetime=lifetime)
    await create_temporary(session, badge_pass_population, lifetime=lifetime)
    columns = ("user_id", "badge", "submission_id")
    for rule in _rules(dialect, now):
        await session.execute(insert(badge_pass_population).from_select(columns, rule))


async def read_pass_population(session: AsyncSession, user_ids: Collection[str] | None = None) -> BadgeAwards:
    """Return the pass table's awards, for ``user_ids`` or for everyone.

    Args:
        session: The session that built the table.
        user_ids: Users whose rows to read, in chunks; ``None`` reads every row.

    Returns:
        ``(user_id, badge) -> submission_id`` for the rows read.
    """
    table = badge_pass_population
    statement = select(table.c.user_id, table.c.badge, table.c.submission_id)
    if user_ids is None:
        rows = (await session.execute(statement)).all()
    else:
        ordered = sorted(user_ids)
        rows = []
        for start in range(0, len(ordered), _USER_CHUNK):
            chunk = ordered[start : start + _USER_CHUNK]
            rows.extend((await session.execute(statement.where(table.c.user_id.in_(chunk)))).all())
    return {(user_id, ArenaBadge(badge)): submission_id for user_id, badge, submission_id in rows}


async def drop_pass_population(session: AsyncSession) -> None:
    """Drop the pass table and the staged inputs, if this session has them."""
    await drop_temporary(session, badge_pass_population)
    await drop_pass_sources(session)
