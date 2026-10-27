#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The PostgreSQL full pass's bounded history reads return the general read's rows, in order (#322).

``arena_badge_read_ranges`` splits a page into read units -- runs of users read
whole, and each heavy user's ``created_at`` intervals -- and the full pass reads
them one after another. Here ``READ_RANGE_ROWS`` is forced small so that nearly
every user is heavy, and the concatenated unit reads are compared row for row,
in order, with the general read: interval boundaries at ties, a user whose every
submission shares one instant, metadata gone stale or missing after staging, and
metadata batches of one row. The stream and the per-user accumulators are
compared too, so the units' boundaries are invisible to the badges.
"""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submissions, arena_users
from shared.enumerations import JudgmentStatus, Verdict
from shared.services import arena_badge_read_ranges as ranges
from shared.services.arena_badge_history import _history_select, stream_history
from shared.services.arena_badge_history_sql import unit_history_select
from shared.services.arena_badge_population_sources import drop_pass_sources, stage_pass_sources
from shared.services.arena_badge_read_ranges import ReadUnit, pass_read_ranges, read_units
from shared.services.arena_badge_user_pass import page_badges
from tests.shared.badge_population_world import T0, World, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_history_pages import _NOW, _submit
from tests.shared.test_arena_badge_user_pass import _busy_user

pytestmark = [pytest.mark.asyncio]

_DONE = JudgmentStatus.DONE
_AC = [(_DONE, Verdict.AC, timedelta())]


async def _page(session: AsyncSession) -> list[str]:
    """Return the users with a submission, in the database's order, as the pass pages them."""
    users = select(arena_users.c.id).where(arena_users.c.id.in_(select(arena_submissions.c.user_id)))
    return list((await session.execute(users.order_by(arena_users.c.id))).scalars())


async def _units(session: AsyncSession, users: list[str]) -> list[ReadUnit]:
    return [unit async for unit in read_units(session, users)]


async def _unit_rows(session: AsyncSession, units: list[ReadUnit]) -> list[tuple[Any, ...]]:
    """Return the rows of every unit, read one unit after another."""
    rows: list[tuple[Any, ...]] = []
    for unit in units:
        rows.extend(tuple(row) for row in (await session.execute(unit_history_select(unit))).all())
    return rows


async def _general_rows(session: AsyncSession, users: list[str]) -> list[tuple[Any, ...]]:
    statement = _history_select(users, staged_members=True, dialect="general")
    return [tuple(row) for row in (await session.execute(statement)).all()]


async def _same(session: AsyncSession, users: list[str]) -> list[ReadUnit]:
    """Assert the unit reads equal the general read, row for row and in order; return the units."""
    units = await _units(session, users)
    assert await _unit_rows(session, units) == await _general_rows(session, users)
    return units


async def _staged(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, rows: int) -> None:
    monkeypatch.setattr(ranges, "READ_RANGE_ROWS", rows)
    await stage_pass_sources(session)


async def _edge_world(session: AsyncSession) -> tuple[World, str]:
    """A world plus one user with every judgment shape, twins at one instant and a lone tie run."""
    world = await build_world(session, random.Random(43), now=_NOW, crowd=7)
    user = await _insert_user(session)
    at = T0 + timedelta(days=1)
    second = timedelta(seconds=1)
    shapes = [
        [(_DONE, Verdict.AC, timedelta()), (_DONE, Verdict.WA, timedelta())],
        [(_DONE, Verdict.AC, timedelta()), (JudgmentStatus.SUPERSEDED, Verdict.WA, second)],
        [(JudgmentStatus.SUPERSEDED, Verdict.AC, timedelta())],
        [(JudgmentStatus.JUDGING, None, timedelta())],
        [],
    ]
    for index, shape in enumerate(shapes):
        await _submit(session, world, user, at + timedelta(minutes=index), shape)
    for _ in range(3):  # three submissions at one instant: ties an interval boundary may fall in
        await _submit(session, world, user, at + timedelta(hours=1), _AC)
    await _submit(session, world, user, at + timedelta(hours=2), _AC)
    return world, user


@pytest.mark.parametrize("rows", [1, 2, 3, 20_000])
async def test_units_read_the_general_rows_for_any_interval_size(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    rows: int,
) -> None:
    session = postgres_badge_session
    _, user = await _edge_world(session)
    await _staged(session, monkeypatch, rows)
    try:
        units = await _same(session, await _page(session))
        heavy = [unit for unit in units if unit.kind == "heavy" and unit.user_ids == (user,)]
        if rows == 20_000:
            assert all(unit.kind == "light" for unit in units)
        else:
            assert len(heavy) >= 2, "a small interval size splits the edge user"
            assert heavy[0].lo is None and heavy[-1].hi is None
            assert all(a.hi == b.lo for a, b in zip(heavy, heavy[1:], strict=False)), "intervals are contiguous"
    finally:
        await drop_pass_sources(session)


@pytest.mark.parametrize("seed", range(3))
async def test_random_worlds_read_the_same_through_units(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    seed: int,
) -> None:
    session = postgres_badge_session
    rng = random.Random(7300 + seed)
    world = await build_world(session, rng, now=_NOW, crowd=11)
    for _ in range(2):
        await _busy_user(session, world, rng)
    await _staged(session, monkeypatch, 7)
    try:
        units = await _same(session, await _page(session))
        assert sum(unit.kind == "heavy" for unit in units) > 2
    finally:
        await drop_pass_sources(session)


async def test_a_user_whose_every_submission_shares_one_instant(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More ties than ``READ_RANGE_ROWS`` stay in one interval: the bound is not a row limit."""
    session = postgres_badge_session
    world = await build_world(session, random.Random(44), now=_NOW, crowd=3)
    user = await _insert_user(session)
    instant = T0 + timedelta(days=2)
    for _ in range(7):
        await _submit(session, world, user, instant, _AC)
    await _staged(session, monkeypatch, 2)
    try:
        starts = (await session.execute(select(pass_read_ranges.c.lo).where(pass_read_ranges.c.user_id == user))).all()
        assert len(starts) == 1, "repeated starts at one instant are one start"
        units = [unit for unit in await _same(session, await _page(session)) if unit.user_ids == (user,)]
        sizes = [len(await _unit_rows(session, [unit])) for unit in units]
        assert sizes == [0, 7], "an empty first interval, then every tie together"
    finally:
        await drop_pass_sources(session)


async def test_ties_at_an_interval_start_are_read_together(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = postgres_badge_session
    world = await build_world(session, random.Random(45), now=_NOW, crowd=3)
    user = await _insert_user(session)
    at = T0 + timedelta(days=3)
    await _submit(session, world, user, at, _AC)
    for _ in range(2):  # the start falls on the second of these
        await _submit(session, world, user, at + timedelta(seconds=1), _AC)
    await _submit(session, world, user, at + timedelta(seconds=2), _AC)
    await _staged(session, monkeypatch, 2)
    try:
        units = [unit for unit in await _same(session, await _page(session)) if unit.user_ids == (user,)]
        assert [len(await _unit_rows(session, [unit])) for unit in units] == [1, 3]
    finally:
        await drop_pass_sources(session)


async def test_stale_and_missing_ranges_still_read_every_row_once(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows added after staging, a user turned heavy since, and deleted starts change sizes, not rows."""
    session = postgres_badge_session
    world, user = await _edge_world(session)
    light = await _insert_user(session)
    await _submit(session, world, light, T0 + timedelta(days=4), _AC)
    await _staged(session, monkeypatch, 2)
    try:
        for offset in (timedelta(days=-30), timedelta(hours=1), timedelta(days=30)):  # before, at, after the starts
            await _submit(session, world, user, T0 + timedelta(days=1) + offset, _AC)
        for minutes in range(5):  # now heavy, with no ranges
            await _submit(session, world, light, T0 + timedelta(days=4, minutes=minutes), _AC)
        await _same(session, await _page(session))
        first = (await session.execute(select(pass_read_ranges.c.lo).order_by(pass_read_ranges.c.lo))).scalar()
        await session.execute(delete(pass_read_ranges).where(pass_read_ranges.c.lo == first))
        await _same(session, await _page(session))
        await session.execute(delete(pass_read_ranges))
        units = await _same(session, await _page(session))
        assert all(unit.kind == "light" for unit in units)
    finally:
        await drop_pass_sources(session)


async def test_metadata_batches_of_one_row_read_the_same(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = postgres_badge_session
    await _edge_world(session)
    await _staged(session, monkeypatch, 1)
    try:
        users = await _page(session)
        whole = await _units(session, users)
        monkeypatch.setattr(ranges, "RANGE_BATCH", 1)
        assert await _units(session, users) == whole
        await _same(session, users)
    finally:
        await drop_pass_sources(session)


async def test_ranges_out_of_page_order_raise(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A range never matched would leave its user read unbounded, so the read refuses."""
    session = postgres_badge_session
    world = await build_world(session, random.Random(46), now=_NOW, crowd=3)
    for _ in range(2):
        user = await _insert_user(session)
        for minutes in range(4):
            await _submit(session, world, user, T0 + timedelta(days=5, minutes=minutes), _AC)
    await _staged(session, monkeypatch, 2)
    try:
        with pytest.raises(RuntimeError, match="does not follow the page's user order"):
            await _units(session, list(reversed(await _page(session))))
    finally:
        await drop_pass_sources(session)


async def test_the_stream_and_the_accumulators_do_not_see_unit_boundaries(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records and per-user badges through many units, empty ones included, equal one whole read's."""
    session = postgres_badge_session
    rng = random.Random(7400)
    world = await build_world(session, rng, now=_NOW, crowd=11)
    await _busy_user(session, world, rng)
    user = await _insert_user(session)
    for _ in range(5):  # an empty first interval for this user
        await _submit(session, world, user, T0 + timedelta(days=6), _AC)
    await _staged(session, monkeypatch, 3)
    try:
        users = await _page(session)
        live = [record async for record in stream_history(session, users, yield_per=3)]  # the general read
        for size in (1, 2, None):
            assert [r async for r in stream_history(session, users, yield_per=size, staged_members=True)] == live
        bounded = await page_badges(session, users, staged_members=True)
        whole = await page_badges(session, users)
        assert bounded == whole
        assert bounded.awards, "the world earns per-user badges"
    finally:
        await drop_pass_sources(session)


def _balanced_sizes(n: int, per: int) -> list[int]:
    """The rule's group sizes, computed independently: rank ``rn`` is in group ``((rn - 1) * m) // n``."""
    m = -(-n // per)
    sizes = [0] * m
    for rank in range(1, n + 1):
        sizes[((rank - 1) * m) // n] += 1
    return sizes


async def _distinct_history(session: AsyncSession, world: World, user: str, count: int) -> None:
    """Insert ``count`` submissions of ``user`` one second apart, without judgments."""
    rows = [
        {
            "id": f"{user[:8]}-{index:08d}",
            "user_id": user,
            "problem_id": world.problems[0],
            "language_id": world.language_id,
            "source_code": "print()",
            "source_hash": f"{user}-{index}",
            "source_size_bytes": 7,
            "created_at": T0 + timedelta(days=8, seconds=index),
        }
        for index in range(count)
    ]
    await session.execute(arena_submissions.insert(), rows)


@pytest.mark.parametrize(
    ("per", "count"),
    [(3, 4), (3, 6), (3, 7), (20_000, 20_368)],
    ids=["just-above-K", "at-2K", "just-above-2K", "20368-at-20000"],
)
async def test_heavy_users_are_cut_into_balanced_groups(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    per: int,
    count: int,
) -> None:
    session = postgres_badge_session
    world = await build_world(session, random.Random(48), now=_NOW, crowd=3)
    user = await _insert_user(session)
    await _distinct_history(session, world, user, count)
    await _staged(session, monkeypatch, per)
    try:
        units = [unit for unit in await _same(session, await _page(session)) if unit.user_ids == (user,)]
        sizes = [len(await _unit_rows(session, [unit])) for unit in units]
        assert sizes == _balanced_sizes(count, per), sizes
        assert max(sizes) <= per and len(sizes) == -(-count // per)
    finally:
        await drop_pass_sources(session)


async def test_the_oracle_matches_the_documented_examples() -> None:
    assert _balanced_sizes(20_368, 20_000) == [10_184, 10_184]
    assert _balanced_sizes(40_000, 20_000) == [20_000, 20_000]
    assert _balanced_sizes(40_001, 20_000) == [13_334, 13_334, 13_333]
    assert _balanced_sizes(7, 3) == [3, 2, 2]


async def test_a_group_start_inside_a_tie_run_takes_the_whole_run(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six ranks in two groups of three, the first four at one instant: the start at rank four is that instant."""
    session = postgres_badge_session
    world = await build_world(session, random.Random(49), now=_NOW, crowd=3)
    user = await _insert_user(session)
    instant = T0 + timedelta(days=9)
    for offset in (0, 0, 0, 0, 1, 2):
        await _submit(session, world, user, instant + timedelta(seconds=offset), _AC)
    await _staged(session, monkeypatch, 3)
    try:
        units = [unit for unit in await _same(session, await _page(session)) if unit.user_ids == (user,)]
        assert [len(await _unit_rows(session, [unit])) for unit in units] == [0, 6]
        assert units[1].lo == instant
    finally:
        await drop_pass_sources(session)
