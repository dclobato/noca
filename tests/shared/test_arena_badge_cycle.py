#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The badge cycle that owns its transactions and commits a full pass by page (#323).

On SQLite: the mode decision, a pass committed one page at a time giving the same
ledger as the single-transaction pass, resume from the cursor after a failed page
without a duplicate notification, abandonment on a rule-version change, an empty
database, and the bounded restage and retry. The lock and the cross-connection
behavior are tested on PostgreSQL.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.db_schema.arena import arena_badge_cycle_state, arena_notifications, arena_user_badges
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_PASS_COLUMNS
from shared.enumerations import Verdict
from shared.services import arena_badge_cycle, arena_badge_reconcile
from shared.services.arena_badge_cycle import BadgeCycleError, CycleOutcome, CycleRequest, run_badge_cycle
from shared.services.arena_badge_data import as_utc
from shared.services.arena_badge_pass_state import load_state_for_update, start_pass
from shared.services.arena_badge_reconcile import StaleBadgePage
from shared.services.arena_badges import BADGE_RULES_VERSION, compute_badge_awards
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

pytestmark = pytest.mark.asyncio

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)
_USERS = 4


async def _world(session: AsyncSession, users: int = _USERS) -> list[str]:
    """Commit ``users`` users who each solved one problem; return their ids, sorted."""
    ids = []
    for index in range(users):
        user = await _new_user(session)
        problem = await _new_problem(session, user)
        await _submit(session, user, problem, Verdict.AC, _JUDGED + timedelta(minutes=index))
        ids.append(user)
    await session.commit()
    return sorted(ids)


async def _state(engine: AsyncEngine) -> dict[str, Any]:
    async with AsyncSession(engine) as session:
        return dict((await session.execute(select(arena_badge_cycle_state))).mappings().one())


async def _ledger(engine: AsyncEngine) -> set[tuple[str, str, str]]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(arena_user_badges.c.user_id, arena_user_badges.c.badge, arena_user_badges.c.submission_id)
        )
        return set(rows.tuples())


async def _notified(engine: AsyncEngine) -> Counter[str]:
    async with AsyncSession(engine) as session:
        return Counter((await session.execute(select(arena_notifications.c.user_id))).scalars())


@pytest.fixture
def one_user_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)


async def test_a_forced_full_pass_commits_every_page_and_completes(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None
) -> None:
    await _world(session)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.pages, result.restages, result.retries) == (
        CycleOutcome.FULL_COMPLETED,
        _USERS,
        0,
        0,
    )
    assert result.inserted == result.counts.inserted == len(await _ledger(engine)) > 0
    assert result.counts.notified == _USERS
    state = await _state(engine)
    assert all(state[name] is None for name in BADGE_PASS_COLUMNS), "no pass is left pending"
    assert as_utc(state["last_reconciled_at"]) == as_utc(state["last_processed_at"]) == _NOW


async def test_the_paged_pass_gives_the_single_transaction_ledger(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None
) -> None:
    await _world(session)
    await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    paged = await _ledger(engine)
    async with AsyncSession(engine) as single:
        assert await compute_badge_awards(single, full_reconcile=True, now=_NOW) == 0
        await single.commit()
    assert await _ledger(engine) == paged, "a single-transaction pass finds nothing to change"
    assert set((await _notified(engine)).values()) == {1}


async def test_a_scheduled_cycle_runs_the_full_pass_only_when_due(engine: AsyncEngine, session: AsyncSession) -> None:
    await _world(session)
    assert (await run_badge_cycle(engine, now=_NOW)).outcome is CycleOutcome.FULL_COMPLETED, "never reconciled"
    soon = await run_badge_cycle(engine, now=_NOW + timedelta(hours=1), reconcile_interval_seconds=86400)
    assert soon.outcome is CycleOutcome.INCREMENTAL
    later = await run_badge_cycle(engine, now=_NOW + timedelta(days=1), reconcile_interval_seconds=86400)
    assert later.outcome is CycleOutcome.FULL_COMPLETED


async def test_a_failed_page_keeps_the_committed_ones_and_the_next_cycle_resumes(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _world(session)
    real = arena_badge_cycle.reconcile_page
    calls = 0

    async def fails_on_the_third(session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("injected failure")
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", fails_on_the_third)
    with pytest.raises(RuntimeError, match="injected failure"):
        await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    state = await _state(engine)
    assert (state["pass_cursor"], state["pass_batches"], state["pass_attempts"]) == (users[1], 2, 1)
    assert state["last_reconciled_at"] is None, "an incomplete pass sets no schedule"
    assert set(await _notified(engine)) == set(users[:2])

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", real)
    resumed = await run_badge_cycle(engine, CycleRequest.SCHEDULED, now=_NOW + timedelta(hours=1))
    assert (resumed.outcome, resumed.pages) == (CycleOutcome.FULL_COMPLETED, _USERS - 2)
    assert resumed.counts.notified == _USERS, "the pass's totals span both attempts"
    assert (await _notified(engine)) == Counter(dict.fromkeys(users, 1)), "no page was published twice"
    state = await _state(engine)
    assert as_utc(state["last_reconciled_at"]) == _NOW, "the schedule counts from the pass's logical instant"


async def test_a_forced_startup_resumes_a_compatible_pass_instead_of_restarting(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None
) -> None:
    users = await _world(session)
    async with AsyncSession(engine) as setup:
        await load_state_for_update(setup, _NOW)
        await start_pass(setup, now=_NOW, rules_version=BADGE_RULES_VERSION)
        await setup.execute(arena_badge_cycle_state.update().values(pass_cursor=users[1], pass_batches=2))
        await setup.commit()
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW + timedelta(hours=1))
    assert (result.outcome, result.pages) == (CycleOutcome.FULL_COMPLETED, _USERS - 2), "only the pages left"
    assert {user for user, _, _ in await _ledger(engine)} == set(users[2:])


async def test_a_pass_from_another_rules_version_is_abandoned_and_a_new_one_runs(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None
) -> None:
    users = await _world(session)
    async with AsyncSession(engine) as setup:
        await load_state_for_update(setup, _NOW)
        await start_pass(setup, now=_NOW - timedelta(days=1), rules_version=BADGE_RULES_VERSION - 1)
        await setup.execute(arena_badge_cycle_state.update().values(pass_cursor=users[-1], pass_batches=_USERS))
        await setup.commit()
    result = await run_badge_cycle(engine, CycleRequest.SCHEDULED, now=_NOW)
    assert (result.outcome, result.pages) == (CycleOutcome.FULL_COMPLETED, _USERS), "a new pass, from the start"
    assert as_utc((await _state(engine))["last_reconciled_at"]) == _NOW


async def test_a_full_pass_on_an_empty_database_completes(engine: AsyncEngine) -> None:
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.pages, result.inserted) == (CycleOutcome.FULL_COMPLETED, 0, 0)
    assert as_utc((await _state(engine))["last_reconciled_at"]) == _NOW


async def test_a_stale_page_restages_then_completes(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _world(session)
    real = arena_badge_cycle.reconcile_page
    stale = {users[1]}

    async def stale_once(session: AsyncSession, page: list[str]) -> Any:
        if stale & set(page):
            stale.clear()
            raise StaleBadgePage("injected")
        return await real(session, page)

    staged: list[int] = []
    real_build = arena_badge_cycle.build_pass_population

    async def counting_build(session: AsyncSession, **kwargs: Any) -> None:
        staged.append(1)
        await real_build(session, **kwargs)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", stale_once)
    monkeypatch.setattr(arena_badge_cycle, "build_pass_population", counting_build)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.restages, result.pages, len(staged)) == (CycleOutcome.FULL_COMPLETED, 1, _USERS, 2)
    assert (await _notified(engine)) == Counter(dict.fromkeys(users, 1))


async def test_restaging_is_bounded_and_keeps_the_cursor(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = await _world(session)
    real = arena_badge_cycle.reconcile_page

    async def always_stale_after_the_first(session: AsyncSession, page: list[str]) -> Any:
        if page[0] != users[0]:
            raise StaleBadgePage("injected")
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", always_stale_after_the_first)
    with pytest.raises(BadgeCycleError, match="2 restages"):
        await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    state = await _state(engine)
    assert (state["pass_cursor"], state["pass_batches"]) == (users[0], 1)


def _db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate=sqlstate))  # type: ignore[arg-type]


@pytest.mark.parametrize("sqlstate", ["40001", "40P01", "23503"])
async def test_a_retryable_page_error_is_retried_with_a_fresh_transaction(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None, monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    users = await _world(session)
    real = arena_badge_cycle.reconcile_page
    failures = {users[2]: 2}  # two failures, then success: within PAGE_ATTEMPTS

    async def flaky(session: AsyncSession, page: list[str]) -> Any:
        if failures.get(page[0], 0):
            failures[page[0]] -= 1
            raise _db_error(sqlstate)
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", flaky)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.retries, result.pages) == (CycleOutcome.FULL_COMPLETED, 2, _USERS)
    assert (await _notified(engine)) == Counter(dict.fromkeys(users, 1))


async def test_retries_are_bounded_and_other_errors_are_not_retried(
    engine: AsyncEngine, session: AsyncSession, one_user_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _world(session)
    attempts: list[str] = []

    async def always(sqlstate: str) -> Any:
        async def failing(session: AsyncSession, page: list[str]) -> Any:
            attempts.append(sqlstate)
            raise _db_error(sqlstate)

        return failing

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", await always("40001"))
    with pytest.raises(DBAPIError):
        await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert attempts == ["40001"] * arena_badge_cycle.PAGE_ATTEMPTS

    attempts.clear()
    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", await always("42P01"))  # undefined table
    with pytest.raises(DBAPIError):
        await run_badge_cycle(engine, CycleRequest.SCHEDULED, now=_NOW)
    assert attempts == ["42P01"], "a non-retryable error is raised at once"
