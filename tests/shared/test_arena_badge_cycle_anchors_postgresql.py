#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Deleted anchors during a paged badge pass on a real PostgreSQL (#323, Phase 4, F4).

The world: a solver solves a problem someone else owns twice, with submissions A
and then B. A anchors the solver's FIRST_SOLVER (X) and first-AC badges; B is the
alternative evidence once A is gone. A second connection deletes A at a chosen
point, and every page must still publish each of its users completely:

* deleted after staging, before the page's snapshot: the page restages, and X is
  re-derived from B, whether B already held it or A's cascade removed the row;
* deleted between the page's snapshot and its anchor lock: the lock fails, the
  page retries, restages, and publishes X on B, with one notification and the
  cursor advanced once;
* deleted after the lock: the delete waits until the page commits;
* deleted again after every restage: the restage bound stops the cycle with
  nothing published and the cursor unchanged;
* a lock-wait deadlock with another transaction (SQLSTATE 40P01) is retried.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.db_schema.arena import arena_submissions
from shared.enumerations import ArenaBadge
from shared.services import arena_badge_cycle, arena_badge_reconcile
from shared.services.arena_badge_cycle import BadgeCycleError, CycleOutcome, CycleRequest, run_badge_cycle
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    committed_badge_engine,
    private_cycle_lock,
    seed,
)
from tests.shared.badge_pg_world import (
    badge_rows,
    cycle_state,
    hold_badge,
    new_problem,
    new_user,
    notification_badges,
    notifications,
    submit,
)

pytestmark = [pytest.mark.asyncio]

_T0 = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _T0 + timedelta(days=3)
_AWARDED = _T0 - timedelta(days=30)
_DEADLOCK = "40P01"


@dataclass(frozen=True)
class _World:
    solver: str
    problem: str
    first: str  # A
    second: str  # B


@pytest_asyncio.fixture
async def engine(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
) -> AsyncIterator[AsyncEngine]:
    yield committed_badge_engine.engine


async def _world(engine: AsyncEngine, *, held_on: str | None = None) -> _World:
    """Commit the solver and A, B; with ``held_on`` ("first"/"second"), X already anchored there."""

    async def build(session: AsyncSession) -> _World:
        owner, solver = await new_user(session), await new_user(session)
        problem = await new_problem(session, owner)
        first = await submit(session, solver, problem, _T0)
        second = await submit(session, solver, problem, _T0 + timedelta(hours=1))
        if held_on is not None:
            anchor = first if held_on == "first" else second
            await hold_badge(session, solver, ArenaBadge.FIRST_SOLVER, anchor, awarded_at=_AWARDED)
        return _World(solver, problem, first, second)

    return await seed(engine, build)  # type: ignore[return-value]


async def _delete(engine: AsyncEngine, submission_id: str) -> None:
    async with engine.begin() as connection:
        await connection.execute(delete(arena_submissions).where(arena_submissions.c.id == submission_id))


def _after_first_stage(monkeypatch: pytest.MonkeyPatch, action: Any) -> list[int]:
    """Run ``action`` once, right after the first staging commits; return the staging count."""
    real = arena_badge_cycle._stage
    stages: list[int] = []

    async def staged(connection: Any, run: Any) -> None:
        await real(connection, run)
        stages.append(1)
        if len(stages) == 1:
            await action()

    monkeypatch.setattr(arena_badge_cycle, "_stage", staged)
    return stages


@pytest.mark.parametrize("held_on", ["second", "first"])
async def test_an_anchor_deleted_before_the_page_restages_and_uses_the_alternative(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, held_on: str
) -> None:
    world = await _world(engine, held_on=held_on)
    before = (await badge_rows(engine, world.solver))[ArenaBadge.FIRST_SOLVER]
    stages = _after_first_stage(monkeypatch, lambda: _delete(engine, world.first))
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.restages, len(stages)) == (CycleOutcome.FULL_COMPLETED, 1, 2)
    rows = await badge_rows(engine, world.solver)
    assert rows[ArenaBadge.FIRST_SOLVER]["submission_id"] == world.second
    assert rows[ArenaBadge.HELLO_WORLD]["submission_id"] == world.second
    announced = await notification_badges(engine, world.solver)
    assert len(announced) == 1, "one notification for the user's new badges"
    if held_on == "second":
        assert rows[ArenaBadge.FIRST_SOLVER]["id"] == before["id"], "B already held X: the row is kept"
        assert rows[ArenaBadge.FIRST_SOLVER]["awarded_at"] == before["awarded_at"]
        assert ArenaBadge.FIRST_SOLVER.value not in announced[0]
    else:
        assert rows[ArenaBadge.FIRST_SOLVER]["id"] != before["id"], "A's cascade removed X: it is earned again"
        assert ArenaBadge.FIRST_SOLVER.value in announced[0] and ArenaBadge.HELLO_WORLD.value in announced[0]


async def test_an_anchor_deleted_between_the_snapshot_and_the_lock_retries_and_restages(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world(engine, held_on="first")
    real = arena_badge_reconcile.protect_anchors
    calls = 0

    async def deleted_first(session: AsyncSession, submission_ids: Collection[str]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await _delete(engine, world.first)  # committed after the page's snapshot
        await real(session, submission_ids)

    monkeypatch.setattr(arena_badge_reconcile, "protect_anchors", deleted_first)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.retries, result.restages) == (CycleOutcome.FULL_COMPLETED, 1, 1)
    rows = await badge_rows(engine, world.solver)
    assert rows[ArenaBadge.FIRST_SOLVER]["submission_id"] == world.second
    assert rows[ArenaBadge.HELLO_WORLD]["submission_id"] == world.second
    assert (await notifications(engine))[world.solver] == 1
    assert result.pages == 1, "the cursor advanced once"


async def test_an_anchor_cannot_be_deleted_until_its_page_commits(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world(engine, held_on="first")  # X already on A: the page leaves it unchanged
    real = arena_badge_reconcile.protect_anchors
    deleter: asyncio.Task[None] | None = None

    async def then_deleted(session: AsyncSession, submission_ids: Collection[str]) -> None:
        nonlocal deleter
        await real(session, submission_ids)  # the anchors are now locked
        deleter = asyncio.create_task(_delete(engine, world.first))
        await asyncio.sleep(0.5)
        assert not deleter.done(), "the delete waits for the page's lock"

    monkeypatch.setattr(arena_badge_reconcile, "protect_anchors", then_deleted)
    try:
        result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
        assert result.outcome is CycleOutcome.FULL_COMPLETED
        assert deleter is not None
        await asyncio.wait_for(deleter, timeout=30)  # the page committed, so the delete went through
    finally:
        if deleter is not None and not deleter.done():
            deleter.cancel()
            with contextlib.suppress(BaseException):
                await deleter
    assert (await notifications(engine))[world.solver] == 1, "the page published, then the delete happened"
    assert ArenaBadge.FIRST_SOLVER not in await badge_rows(engine, world.solver), "A's cascade, after publication"

    monkeypatch.setattr(arena_badge_reconcile, "protect_anchors", real)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(days=1))
    rows = await badge_rows(engine, world.solver)
    assert rows[ArenaBadge.FIRST_SOLVER]["submission_id"] == world.second, "the next full pass re-derived it"


async def test_restaging_is_bounded_when_anchors_keep_disappearing(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def build(session: AsyncSession) -> tuple[str, list[str]]:
        owner, solver = await new_user(session), await new_user(session)
        problem = await new_problem(session, owner)
        ids = [await submit(session, solver, problem, _T0 + timedelta(hours=index)) for index in range(4)]
        return solver, ids

    solver, ids = await seed(engine, build)  # type: ignore[misc]
    remaining = list(ids)
    real = arena_badge_cycle._stage

    async def staged_then_deleted(connection: Any, run: Any) -> None:
        await real(connection, run)
        await _delete(engine, remaining.pop(0))  # the anchor just staged

    monkeypatch.setattr(arena_badge_cycle, "_stage", staged_then_deleted)
    with pytest.raises(BadgeCycleError, match="2 restages"):
        await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    state = await cycle_state(engine)
    assert (state["pass_cursor"], state["pass_batches"]) == (None, 0), "no page was committed"
    assert await badge_rows(engine, solver) == {}
    assert (await notifications(engine))[solver] == 0


async def test_a_lock_wait_deadlock_is_retried(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    async def build(session: AsyncSession) -> list[str]:
        ids = []
        for _ in range(2):
            user = await new_user(session)
            ids.append(await submit(session, user, await new_problem(session, user), _T0))
        return sorted(ids)

    low, high = await seed(engine, build)  # type: ignore[misc]
    real = arena_badge_reconcile.protect_anchors
    calls = 0
    rival_states: list[str | None] = []  # the rival's SQLSTATE, or None when it got its lock
    page_states: list[str | None] = []  # the first page attempt's SQLSTATE, when it was the victim

    async def deadlocked(session: AsyncSession, submission_ids: Collection[str]) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            await real(session, submission_ids)
            return
        async with engine.connect() as rival:
            await rival.begin()
            await rival.execute(select(arena_submissions.c.id).where(arena_submissions.c.id == high).with_for_update())
            page = asyncio.create_task(real(session, submission_ids))  # locks low, then waits for high
            await asyncio.sleep(0.5)
            try:
                await rival.execute(
                    select(arena_submissions.c.id).where(arena_submissions.c.id == low).with_for_update()
                )
                rival_states.append(None)
            except DBAPIError as error:  # PostgreSQL may pick the rival as the deadlock's victim
                rival_states.append(_sqlstate(error))
            await rival.rollback()
            try:
                await page
            except DBAPIError as error:  # or the page, which the cycle then retries
                page_states.append(_sqlstate(error))
                raise

    monkeypatch.setattr(arena_badge_reconcile, "protect_anchors", deadlocked)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert result.outcome is CycleOutcome.FULL_COMPLETED
    # Exactly one side was aborted, and only by a deadlock: the rival, or the page, which was retried.
    observed = (tuple(rival_states), tuple(page_states), result.retries)
    assert observed in {((_DEADLOCK,), (), 0), ((None,), (_DEADLOCK,), 1)}, observed


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)
