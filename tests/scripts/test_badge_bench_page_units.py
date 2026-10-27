#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``explain-pages`` captures every history read unit of a page, or refuses the page (#322).

The capture drains the tree's own stream and classifies each statement by its
execution option; :func:`refusal` accepts it only if the captured units are
exactly the tree's own enumeration. Here the check is driven with crafted
captures -- missing, duplicate, reordered, extra and unclassified -- and with
real streams: one with an empty interval, one that fails after an earlier unit
succeeded, ones that send an untagged read (plain, ``WITH`` or after a comment)
before the first unit or after a valid one, and older-tree streams of one or two
untagged reads.
"""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.badge_bench import page_units
from scripts.badge_bench.page_units import (
    Capture,
    capture_page,
    expected_units,
    is_savepoint_command,
    refusal,
    unit_key,
    unit_page,
)
from shared.services import arena_badge_history as history
from shared.services import arena_badge_read_ranges as ranges
from shared.services.arena_badge_population_sources import drop_pass_sources, stage_pass_sources
from tests.shared.badge_population_world import T0, _insert_user, build_world
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_history_pages import _NOW, _submit
from tests.shared.test_arena_badge_read_units import _AC, _page

_UNITS = [ranges.ReadUnit(0, "light", ("a", "b")), ranges.ReadUnit(1, "heavy", ("c",), None, T0)]
_UNITS.append(ranges.ReadUnit(2, "heavy", ("c",), T0, None))


def _captured(*units: ranges.ReadUnit, **extra: Any) -> Capture:
    return Capture(history=[(unit_key(unit), "SELECT ...", ()) for unit in units], **extra)


def test_the_exact_sequence_of_units_is_accepted() -> None:
    assert refusal(_UNITS, _captured(*_UNITS)) is None


@pytest.mark.parametrize(
    ("units", "reason"),
    [
        (_UNITS[:2], "captured 2 of 3 units; missing"),
        ([*_UNITS, _UNITS[1]], "duplicate unit"),
        ([_UNITS[0], _UNITS[2], _UNITS[1]], "out of order"),
        ([*_UNITS, ranges.ReadUnit(3, "light", ("d",))], "unexpected"),
        ([], "captured 0 of 3 units"),
    ],
    ids=["missing", "duplicate", "reordered", "extra", "nothing"],
)
def test_any_other_sequence_is_refused(units: list[ranges.ReadUnit], reason: str) -> None:
    assert reason in (refusal(_UNITS, _captured(*units)) or "")


def test_a_complete_capture_with_an_unclassified_select_or_an_error_is_refused() -> None:
    assert "unclassified" in (refusal(_UNITS, _captured(*_UNITS, unclassified=["SELECT 1"])) or "")
    assert "the stream raised after 3 unit(s)" in (refusal(_UNITS, _captured(*_UNITS, error="boom")) or "")


async def _world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> str:
    """Stage a world with ``READ_RANGE_ROWS`` 2 and a user whose first interval is empty; return that user."""
    world = await build_world(session, random.Random(47), now=_NOW, crowd=5)
    user = await _insert_user(session)
    for _ in range(5):  # all at one instant: the first interval is empty
        await _submit(session, world, user, T0 + timedelta(days=7), _AC)
    monkeypatch.setattr(ranges, "READ_RANGE_ROWS", 2)
    await stage_pass_sources(session)
    return user


async def test_every_unit_is_captured_empty_ones_included(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = postgres_badge_session
    user = await _world(session, monkeypatch)
    try:
        ids = await _page(session)
        expected = await expected_units(session, ids)
        capture = await capture_page(session, session.get_bind(), ids)
        assert refusal(expected, capture) is None
        assert len(capture.history) == len(expected) > 2 and capture.metadata
        empty = [unit for unit in expected if unit.user_ids == (user,) and unit.lo is None]
        assert len(empty) == 1 and (await unit_page(session, empty[0], ids)).rows["arena_submissions"] == 0
        whole = await unit_page(session, "page", ids)
        assert capture.records == whole.rows["arena_submissions"]
    finally:
        await drop_pass_sources(session)


@pytest.mark.parametrize("preceding", ["nonempty", "empty"])
async def test_a_stream_failing_after_an_earlier_unit_is_refused(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    preceding: str,
) -> None:
    """A stream that fails partway is refused, whatever the unit before the failure held.

    Units are ordered by user id, and the ids are random, so which unit comes
    first varies from run to run. The failure is therefore injected right after a
    unit chosen by its rows -- the first unit with rows, or the edge user's empty
    first interval -- never after a fixed ordinal.
    """
    session = postgres_badge_session
    edge = await _world(session, monkeypatch)
    real = history.unit_history_select
    try:
        ids = await _page(session)
        expected = await expected_units(session, ids)
        rows = [(await unit_page(session, unit, ids)).rows["arena_submissions"] for unit in expected]
        if preceding == "nonempty":
            before = next(index for index, count in enumerate(rows) if count > 0)
        else:
            before = next(i for i, unit in enumerate(expected) if unit.user_ids == (edge,) and unit.lo is None)
            assert rows[before] == 0, "the edge user's first interval is empty"
        failing = before + 1
        assert failing < len(expected)

        def fails_after_the_chosen_unit(unit: ranges.ReadUnit) -> Any:
            if unit.ordinal == failing:
                raise RuntimeError("injected failure")
            return real(unit)

        monkeypatch.setattr(history, "unit_history_select", fails_after_the_chosen_unit)
        capture = await capture_page(session, session.get_bind(), ids)
        assert len(capture.history) == failing, "every unit before the failure was captured"
        assert capture.records == sum(rows[:failing]), "and streamed in full"
        if preceding == "nonempty":
            assert capture.records > 0
        message = f"the stream raised after {failing} unit(s): RuntimeError: injected failure"
        assert message in (refusal(expected, capture) or "")
    finally:
        await drop_pass_sources(session)


_EXTRA_READS = {
    "select": "SELECT 1",
    "with": "WITH extra AS (SELECT id FROM arena_submissions) SELECT count(*) FROM extra",
    "comment": "/* an extra read */ SELECT count(*) FROM arena_submissions",
    "line-comment": "-- SAVEPOINT x\nSELECT count(*) FROM arena_submissions",
}


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("read", list(_EXTRA_READS), ids=list(_EXTRA_READS))
async def test_an_untagged_read_during_the_stream_is_refused(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    where: str,
) -> None:
    """An extra read before the first unit, or after a valid one, refuses the page however it starts."""
    session = postgres_badge_session
    await _world(session, monkeypatch)
    real = history.read_units

    async def with_a_stray_read(inner: AsyncSession, user_ids: list[str]) -> AsyncIterator[ranges.ReadUnit]:
        if where == "before":
            await inner.execute(text(_EXTRA_READS[read]))
        async for unit in real(inner, user_ids):
            yield unit
            if where == "after" and unit.ordinal == 0:  # runs once the first unit was read
                await inner.execute(text(_EXTRA_READS[read]))

    try:
        ids = await _page(session)
        expected = await expected_units(session, ids)
        monkeypatch.setattr(history, "read_units", with_a_stray_read)
        capture = await capture_page(session, session.get_bind(), ids)
        assert len(capture.history) == len(expected), "every tagged unit was still captured"
        assert "1 unclassified statement(s)" in (refusal(expected, capture) or "")
    finally:
        await drop_pass_sources(session)


@pytest.mark.parametrize(
    ("statement", "allowed"),
    [
        ("SAVEPOINT sa_savepoint_1", True),
        ("RELEASE SAVEPOINT sa_savepoint_1", True),
        ("ROLLBACK TO SAVEPOINT sa_savepoint_1", True),
        ('  /* note */ -- note\n savepoint "a b";', True),
        ("SAVEPOINT a; SELECT 1", False),
        ("SAVEPOINTS a", False),
        ("SAVEPOINT", False),
        ("ROLLBACK", False),
        ("/* SAVEPOINT a */ SELECT 1", False),
        ("-- SAVEPOINT a", False),
        ("WITH extra AS (SELECT 1) SELECT * FROM extra", False),
    ],
)
def test_only_a_complete_savepoint_command_is_ignored(statement: str, allowed: bool) -> None:
    assert is_savepoint_command(statement) is allowed


async def _legacy_stream(reads: list[str]) -> Any:
    """A stream like an older tree's: untagged reads, each in a savepoint, yielding nothing."""

    async def stream(session: AsyncSession, _ids: list[str], *, staged_members: bool) -> AsyncIterator[Any]:
        for read in reads:
            savepoint = await session.begin_nested()
            await session.execute(text(read))
            await savepoint.rollback()
        return
        yield

    return stream


@pytest.mark.parametrize(
    ("reads", "reason"),
    [
        (["SELECT count(*) FROM arena_submissions"], None),
        (["SELECT count(*) FROM arena_submissions", _EXTRA_READS["with"]], "duplicate unit"),
        (["SELECT count(*) FROM arena_submissions", _EXTRA_READS["comment"]], "duplicate unit"),
    ],
    ids=["one-read", "plus-with", "plus-comment"],
)
async def test_an_older_tree_is_one_read_and_any_second_one_is_refused(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    reads: list[str],
    reason: str | None,
) -> None:
    session = postgres_badge_session
    await _world(session, monkeypatch)
    try:
        ids = await _page(session)
        monkeypatch.setattr(page_units, "units_module", lambda: None)
        monkeypatch.setattr(history, "stream_history", await _legacy_stream(reads))
        expected = await expected_units(session, ids)
        capture = await capture_page(session, session.get_bind(), ids)
        assert expected == [page_units.LEGACY] and len(capture.history) == len(reads)
        found = refusal(expected, capture)
        assert found is None if reason is None else reason in (found or "")
    finally:
        await drop_pass_sources(session)
