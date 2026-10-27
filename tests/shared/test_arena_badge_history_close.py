#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Closing the history stream early ends its read before ``aclose`` returns (#322).

Each read runs in a savepoint that its own generator rolls back. ``stream_history``
delegates to that generator, and to the unit iterator, so closing the outer stream
must close them too, at once: otherwise the rollback waits for the event loop to
finalize the abandoned generator, and dropping the staged tables meanwhile runs
against a live savepoint and portal. The checks run with garbage collection off
and with no ``await`` between the close and the assertion, so nothing but the
close itself can have ended the read.
"""

from __future__ import annotations

import gc
from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.arena_badge_history import stream_history
from shared.services.arena_badge_population_sources import drop_pass_sources
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_read_units import _edge_world, _page, _staged, _units

pytestmark = [pytest.mark.asyncio]


@pytest.fixture
def no_gc() -> Iterator[None]:
    """Keep the collector from finalizing an abandoned generator during the test."""
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.mark.parametrize("kind", ["general", "light", "heavy"])
async def test_an_early_close_rolls_the_read_back_before_it_returns(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    no_gc: None,
    kind: str,
) -> None:
    session = postgres_badge_session
    _, heavy_user = await _edge_world(session)
    await _staged(session, monkeypatch, 2)  # the edge user is cut into several heavy units
    try:
        page = await _page(session)
        units = await _units(session, page)
        light = next(unit for unit in units if unit.kind == "light").user_ids[0]
        stop_at = heavy_user if kind == "heavy" else light
        stream = stream_history(session, page, staged_members=kind != "general")
        async for record in stream:
            if record.user_id == stop_at:
                break
        assert session.in_nested_transaction(), "the read is open mid-stream"
        await stream.aclose()
        assert not session.in_nested_transaction(), "the read's savepoint is rolled back by the close itself"
    finally:
        await drop_pass_sources(session)  # raises if a portal still holds the staged tables


async def test_a_fully_read_stream_leaves_no_savepoint(
    postgres_badge_session: AsyncSession,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    no_gc: None,
) -> None:
    session = postgres_badge_session
    await _edge_world(session)
    await _staged(session, monkeypatch, 2)
    try:
        records = [record async for record in stream_history(session, await _page(session), staged_members=True)]
        assert records and not session.in_nested_transaction()
    finally:
        await drop_pass_sources(session)
