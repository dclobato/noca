#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Consistency and concurrency of the paged badge cycle on a real PostgreSQL (#323, Phase 4).

Each test commits its world to a private schema and runs ``run_badge_cycle`` while
a second connection watches or changes the data at a chosen point:

* each page, and the cursor with it, is visible to another connection as soon as
  that page commits;
* a second cycle skips while one runs, and the single-transaction pass waits;
* a heavy user's interval reads use the staged range table across the staging
  commit and every page commit;
* a rejudge committed between two interval reads of one heavy user doesn't
  change that page: the page reads one ``REPEATABLE READ`` snapshot;
* a judgment committed late, within the lookback, is caught by the next
  incremental pass;
* a rejudge or a membership change after staging follows the documented read
  model, and the next full pass corrects it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.enumerations import ArenaBadge, ArenaClassMembershipStatus, Verdict
from shared.services import arena_badge_cycle, arena_badge_history, arena_badge_read_ranges, arena_badge_reconcile
from shared.services.arena_badge_cycle import CycleOutcome, CycleRequest, run_badge_cycle
from shared.services.arena_badges import compute_badge_awards
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    committed_badge_engine,
    private_cycle_lock,
    seed,
)
from tests.shared.badge_pg_world import (
    assert_single_pass_changes_nothing,
    badge_rows,
    cycle_state,
    new_problem,
    new_set,
    new_user,
    notifications,
    rejudge,
    semantic_state,
    set_membership,
    submit,
)

pytestmark = [pytest.mark.asyncio]

_T0 = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _T0 + timedelta(days=3)


@pytest_asyncio.fixture
async def engine(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
) -> AsyncIterator[AsyncEngine]:
    """The committed schema's engine, with this test's private cycle lock."""
    yield committed_badge_engine.engine


async def _solvers(engine: AsyncEngine, users: int) -> list[str]:
    """Commit ``users`` users who each solved a problem of their own; return their ids, sorted."""

    async def build(session: AsyncSession) -> list[str]:
        ids = []
        for index in range(users):
            user = await new_user(session)
            await submit(session, user, await new_problem(session, user), _T0 + timedelta(minutes=index))
            ids.append(user)
        return sorted(ids)

    return await seed(engine, build)  # type: ignore[return-value]


async def _heavy(engine: AsyncEngine, submissions: int) -> tuple[str, list[str]]:
    """Commit a user with ``submissions`` accepted submissions an hour apart; return them, oldest first."""

    async def build(session: AsyncSession) -> tuple[str, list[str]]:
        user = await new_user(session)
        ids = [
            await submit(session, user, await new_problem(session, user), _T0 + timedelta(hours=index))
            for index in range(submissions)
        ]
        return user, ids

    return await seed(engine, build)  # type: ignore[return-value]


async def test_each_committed_page_is_visible_to_another_connection_mid_cycle(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    users = await _solvers(engine, 3)
    real = arena_badge_cycle.reconcile_page
    seen: list[tuple[Any, int, list[bool]]] = []

    async def peeking(session: AsyncSession, page: list[str]) -> Any:
        state = await cycle_state(engine)  # an independent connection: committed state only
        published = [bool(await badge_rows(engine, user)) for user in users]
        seen.append((state["pass_cursor"], state["pass_batches"], published))
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", peeking)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert result.pages == 3
    assert seen == [
        (None, 0, [False, False, False]),
        (users[0], 1, [True, False, False]),
        (users[1], 2, [True, True, False]),
    ], "each page and its cursor were committed together, before the next page began"


async def test_a_second_cycle_skips_and_the_single_transaction_pass_waits(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _solvers(engine, 2)
    real = arena_badge_cycle.reconcile_page
    inside, release = asyncio.Event(), asyncio.Event()

    async def paused(session: AsyncSession, page: list[str]) -> Any:
        inside.set()
        await release.wait()
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", paused)
    first = asyncio.create_task(run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW))
    caller = AsyncSession(engine)
    single: asyncio.Task[int] | None = None
    try:
        await asyncio.wait_for(inside.wait(), timeout=30)
        second = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
        assert second.outcome is CycleOutcome.SKIPPED, "the first cycle holds the lock between its commits"

        single = asyncio.create_task(compute_badge_awards(caller, full_reconcile=True, now=_NOW))
        await asyncio.sleep(0.5)
        assert not single.done(), "the single-transaction pass waits for the cycle lock"
        release.set()
        assert (await asyncio.wait_for(first, timeout=60)).outcome is CycleOutcome.FULL_COMPLETED
        assert await asyncio.wait_for(single, timeout=60) == 0, "it then runs over the complete ledger"
        async with AsyncSession(engine) as committed:
            paged = await semantic_state(committed)
        assert await semantic_state(caller) == paged, "and, inside its transaction, changes none of it"
    finally:
        # A failure must not leave a task or a transaction holding the schema the fixture drops.
        release.set()
        for task in (first, single):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                with contextlib.suppress(BaseException):
                    await task
        await caller.rollback()
        await caller.close()


async def test_a_heavy_user_reads_its_staged_intervals_across_every_commit(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    monkeypatch.setattr(arena_badge_read_ranges, "READ_RANGE_ROWS", 2)
    heavy, _ = await _heavy(engine, 6)
    await _solvers(engine, 2)
    real = arena_badge_cycle.reconcile_page
    ranges: list[int] = []

    async def counting(session: AsyncSession, page: list[str]) -> Any:
        staged = await session.execute(text("SELECT count(*) FROM pg_temp.badge_pass_read_ranges"))
        ranges.append(int(staged.scalar_one()))
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", counting)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert result.pages == 3
    assert len(ranges) == 3 and min(ranges) > 0, "the staged ranges survived the staging and page commits"
    assert ArenaBadge.HELLO_WORLD in await badge_rows(engine, heavy)
    await assert_single_pass_changes_nothing(engine, _NOW)


async def test_a_rejudge_between_two_reads_of_one_heavy_user_does_not_change_the_page(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_badge_read_ranges, "READ_RANGE_ROWS", 2)
    heavy, ids = await _heavy(engine, 6)
    target = ids[-1]  # in the heavy user's last interval
    real = arena_badge_history._stream
    reads = 0
    verdicts: dict[str, str | None] = {}

    async def rejudged_between(session: AsyncSession, statement: Any) -> AsyncGenerator[Any]:
        nonlocal reads
        reads += 1
        if reads == 2:  # after the first interval, before the second

            async def change(other: AsyncSession) -> None:
                await rejudge(other, target, Verdict.WA)

            await seed(engine, change)
        async for record in real(session, statement):
            verdicts[record.submission_id] = record.active.verdict if record.active else None
            yield record

    monkeypatch.setattr(arena_badge_history, "_stream", rejudged_between)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert reads >= 3, "the heavy user was read in several intervals"
    assert verdicts[target] == Verdict.AC.value, "the page read the snapshot it began with"
    assert set(verdicts) == set(ids), "every submission of the heavy user was read once"
    assert heavy in await notifications(engine)


async def test_a_judgment_committed_late_within_the_lookback_is_caught_by_the_next_incremental(
    engine: AsyncEngine,
) -> None:
    late = await seed(engine, new_user)  # committed, with no submission yet
    pending = AsyncSession(engine)
    async with pending.begin():
        problem = await new_problem(pending, late)  # type: ignore[arg-type]
        await submit(pending, late, problem, _NOW - timedelta(minutes=1))  # type: ignore[arg-type]
        # Uncommitted while the full pass runs: the pass cannot see it.
        full = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
        assert full.outcome is CycleOutcome.FULL_COMPLETED
    await pending.close()
    assert (await cycle_state(engine))["last_processed_at"] == _NOW, "the watermark stops at the pass's start"
    assert await badge_rows(engine, late) == {}  # type: ignore[arg-type]

    incremental = await run_badge_cycle(engine, now=_NOW + timedelta(minutes=2), lookback_seconds=600)
    assert incremental.outcome is CycleOutcome.INCREMENTAL
    assert ArenaBadge.HELLO_WORLD in await badge_rows(engine, late), "the late judgment was not lost"  # type: ignore[arg-type]


async def test_a_rejudge_after_staging_is_corrected_by_the_next_full_pass(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def build(session: AsyncSession) -> tuple[str, str, str]:
        owner, solver = await new_user(session), await new_user(session)
        problem = await new_problem(session, owner)
        first = await submit(session, solver, problem, _T0)
        second = await submit(session, solver, problem, _T0 + timedelta(hours=1))
        return solver, first, second

    solver, first, second = await seed(engine, build)  # type: ignore[misc]
    real_stage = arena_badge_cycle._stage

    async def rejudged_after(connection: Any, run: Any) -> None:
        await real_stage(connection, run)

        async def change(other: AsyncSession) -> None:
            await rejudge(other, first, Verdict.WA)

        await seed(engine, change)

    monkeypatch.setattr(arena_badge_cycle, "_stage", rejudged_after)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    rows = await badge_rows(engine, solver)
    assert rows[ArenaBadge.FIRST_SOLVER]["submission_id"] == first, "the staged population, read before the rejudge"
    assert rows[ArenaBadge.HELLO_WORLD]["submission_id"] == second, "the page read the rejudge"

    monkeypatch.setattr(arena_badge_cycle, "_stage", real_stage)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(days=1))
    corrected = await badge_rows(engine, solver)
    assert corrected[ArenaBadge.FIRST_SOLVER]["submission_id"] == second, "the next full pass re-anchored it"
    assert corrected[ArenaBadge.FIRST_SOLVER]["id"] == rows[ArenaBadge.FIRST_SOLVER]["id"]
    await assert_single_pass_changes_nothing(engine, _NOW + timedelta(days=1))


async def test_a_membership_change_after_staging_is_corrected_by_the_next_full_pass(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def build(session: AsyncSession) -> tuple[str, str]:
        owner, member = await new_user(session), await new_user(session)
        problem = await new_problem(session, owner)
        class_id, set_id = await new_set(
            session, owner, [problem], starts_on=_T0, deadline=_T0 + timedelta(days=2), members=[member]
        )
        await submit(session, member, problem, _T0 + timedelta(hours=1), problem_set_id=set_id)
        return member, class_id

    member, class_id = await seed(engine, build)  # type: ignore[misc]
    real_stage = arena_badge_cycle._stage

    async def removed_after(connection: Any, run: Any) -> None:
        await real_stage(connection, run)

        async def change(other: AsyncSession) -> None:
            await set_membership(
                other, class_id, member, ArenaClassMembershipStatus.REMOVED, on=(_T0 + timedelta(days=1)).date()
            )

        await seed(engine, change)

    monkeypatch.setattr(arena_badge_cycle, "_stage", removed_after)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert ArenaBadge.EARLY_BIRD in await badge_rows(engine, member), "the page used the staged membership"

    monkeypatch.setattr(arena_badge_cycle, "_stage", real_stage)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(days=1))
    assert ArenaBadge.EARLY_BIRD not in await badge_rows(engine, member), "the next full pass revoked it"
    await assert_single_pass_changes_nothing(engine, _NOW + timedelta(days=1))
