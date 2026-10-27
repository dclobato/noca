#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""How a badge cycle starts and completes on a real PostgreSQL (#323, Phase 4, §7).

A pass is interrupted for real, after two of its four pages committed, and then:

* a forced startup resumes it: same pass identity and logical instant, only the
  pages left, totals across both attempts, no user announced twice;
* a rules upgrade abandons it: a new pass identity at the new version runs every
  page from the start, and announces nobody twice;

and with nothing left to do:

* a quiet full pass and a quiet incremental change no ledger, announcement or
  streak row, and record their completion and watermark;
* a full pass over an empty database completes, with no pass left pending.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.db_schema.arena.arena_badge_cycle_state import BADGE_PASS_COLUMNS
from shared.services import arena_badge_cycle, arena_badge_reconcile
from shared.services.arena_badge_cycle import CycleOutcome, CycleRequest, run_badge_cycle
from shared.services.arena_badge_data import as_utc
from shared.services.arena_badges import BADGE_RULES_VERSION
from tests.shared.badge_committed_schema import (  # noqa: F401
    CommittedSchema,
    committed_badge_engine,
    private_cycle_lock,
    seed,
)
from tests.shared.badge_pg_world import (
    assert_single_pass_changes_nothing,
    cycle_state,
    new_problem,
    new_user,
    notifications,
    semantic_state,
    submit,
)

pytestmark = [pytest.mark.asyncio]

_T0 = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _T0 + timedelta(days=3)
_LATER = _NOW + timedelta(hours=1)
_USERS = 4


@pytest_asyncio.fixture
async def engine(
    committed_badge_engine: CommittedSchema,  # noqa: F811
    private_cycle_lock: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncEngine]:
    """The committed schema's engine, with this test's private lock and one user per page."""
    monkeypatch.setattr(arena_badge_reconcile, "USER_BATCH", 1)
    yield committed_badge_engine.engine


async def _solvers(engine: AsyncEngine) -> list[str]:
    """Commit ``_USERS`` users who each solved a problem of their own; return their ids, sorted."""

    async def build(session: AsyncSession) -> list[str]:
        ids = []
        for index in range(_USERS):
            user = await new_user(session)
            await submit(session, user, await new_problem(session, user), _T0 + timedelta(minutes=index))
            ids.append(user)
        return sorted(ids)

    return await seed(engine, build)  # type: ignore[return-value]


async def _interrupted(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], dict[str, Any]]:
    """Fail a forced pass at its third page; return the users and the committed cycle state."""
    users = await _solvers(engine)
    real = arena_badge_cycle.reconcile_page
    calls = 0

    async def fails_on_the_third(session: AsyncSession, page: list[str]) -> Any:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("interrupted")
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", fails_on_the_third)
    with pytest.raises(RuntimeError, match="interrupted"):
        await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", real)
    state = await cycle_state(engine)
    assert (state["pass_cursor"], state["pass_batches"], state["pass_notified"], state["pass_attempts"]) == (
        users[1],
        2,
        2,
        1,
    ), "two pages committed, with their cursor and totals"
    assert state["pass_rules_version"] == BADGE_RULES_VERSION
    assert state["last_reconciled_at"] is None, "an incomplete pass sets no schedule"
    assert await notifications(engine) == Counter(dict.fromkeys(users[:2], 1))
    return users, state


def _first_page_state(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record the committed cycle state as each page of the next cycle begins."""
    real = arena_badge_cycle.reconcile_page
    seen: list[dict[str, Any]] = []

    async def peeking(session: AsyncSession, page: list[str]) -> Any:
        seen.append(await cycle_state(engine))  # an independent connection: committed state only
        return await real(session, page)

    monkeypatch.setattr(arena_badge_cycle, "reconcile_page", peeking)
    return seen


def _assert_completed(state: dict[str, Any], *, reconciled: datetime, processed: datetime) -> None:
    assert all(state[name] is None for name in BADGE_PASS_COLUMNS), "no pass is left pending"
    assert as_utc(state["last_reconciled_at"]) == reconciled
    assert as_utc(state["last_processed_at"]) == processed


async def test_a_forced_startup_resumes_the_interrupted_pass_without_announcing_twice(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    users, interrupted = await _interrupted(engine, monkeypatch)
    seen = _first_page_state(engine, monkeypatch)
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_LATER)
    assert (result.outcome, result.pages) == (CycleOutcome.FULL_COMPLETED, _USERS - 2), "only the pages left"
    assert result.counts.notified == _USERS, "the pass's totals span both attempts"
    resumed = seen[0]
    assert (resumed["pass_id"], resumed["pass_cursor"], resumed["pass_batches"]) == (
        interrupted["pass_id"],
        users[1],
        2,
    ), "the same pass, from its durable cursor"
    assert as_utc(resumed["pass_now"]) == _NOW, "with the logical instant it began with"
    assert resumed["pass_attempts"] == 2
    assert await notifications(engine) == Counter(dict.fromkeys(users, 1)), "no page was published twice"
    _assert_completed(await cycle_state(engine), reconciled=_NOW, processed=_NOW)
    await assert_single_pass_changes_nothing(engine, _NOW)


async def test_a_rules_upgrade_abandons_the_interrupted_pass_for_a_new_one(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    users, interrupted = await _interrupted(engine, monkeypatch)
    upgraded = BADGE_RULES_VERSION + 1
    monkeypatch.setattr(arena_badge_cycle, "BADGE_RULES_VERSION", upgraded)
    seen = _first_page_state(engine, monkeypatch)
    result = await run_badge_cycle(engine, CycleRequest.SCHEDULED, now=_LATER)
    assert (result.outcome, result.pages) == (CycleOutcome.FULL_COMPLETED, _USERS), "every page, from the start"
    fresh = seen[0]
    assert fresh["pass_id"] != interrupted["pass_id"], "a new pass identity"
    assert (fresh["pass_rules_version"], fresh["pass_cursor"], fresh["pass_batches"], fresh["pass_attempts"]) == (
        upgraded,
        None,
        0,
        1,
    )
    assert as_utc(fresh["pass_now"]) == _LATER
    assert result.counts.notified == _USERS - 2, "the new pass's own totals: only the users not yet announced"
    assert await notifications(engine) == Counter(dict.fromkeys(users, 1)), "nobody was announced twice"
    _assert_completed(await cycle_state(engine), reconciled=_LATER, processed=_LATER)


async def test_a_quiet_full_pass_and_incremental_change_nothing_and_record_completion(engine: AsyncEngine) -> None:
    await _solvers(engine)
    assert (await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)).outcome is CycleOutcome.FULL_COMPLETED
    async with AsyncSession(engine) as session:
        settled = await semantic_state(session)

    quiet = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_LATER)
    assert (quiet.outcome, quiet.inserted, quiet.pages) == (CycleOutcome.FULL_COMPLETED, 0, _USERS)
    assert (quiet.counts.inserted, quiet.counts.reanchored, quiet.counts.revoked, quiet.counts.notified) == (0, 0, 0, 0)
    async with AsyncSession(engine) as session:
        assert await semantic_state(session) == settled, "no ledger, announcement or streak row changed"
    _assert_completed(await cycle_state(engine), reconciled=_LATER, processed=_LATER)

    later = _LATER + timedelta(minutes=5)
    incremental = await run_badge_cycle(engine, now=later, reconcile_interval_seconds=86400)
    assert (incremental.outcome, incremental.inserted) == (CycleOutcome.INCREMENTAL, 0)
    async with AsyncSession(engine) as session:
        assert await semantic_state(session) == settled
    _assert_completed(await cycle_state(engine), reconciled=_LATER, processed=_LATER)


async def test_a_full_pass_over_an_empty_database_completes_with_nothing_pending(engine: AsyncEngine) -> None:
    result = await run_badge_cycle(engine, CycleRequest.FORCE_FULL, now=_NOW)
    assert (result.outcome, result.pages, result.inserted) == (CycleOutcome.FULL_COMPLETED, 0, 0)
    _assert_completed(await cycle_state(engine), reconciled=_NOW, processed=_NOW)
    async with AsyncSession(engine) as session:
        assert all(rows == [] for rows in (await semantic_state(session)).values())
