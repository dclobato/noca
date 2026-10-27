#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The badge cycle-state row: watermark rule, schedule and pass progress (#323).

A completed full pass leaves the watermark at its start -- for a single
transaction, its ``now`` -- never at the newest judgment it saw, and never moves
it backwards. An incremental pass leaves it alone while a paged pass is pending.
The progress helpers record a paged pass's cursor and counts, and clear them all
when it completes or is abandoned.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_badge_cycle_state
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_PASS_COLUMNS
from shared.enumerations import ArenaBadge, Verdict
from shared.services.arena_badge_data import as_utc
from shared.services.arena_badge_pass_state import (
    abandon_pass,
    advance_pass,
    complete_owned_pass,
    load_state_for_update,
    pending_pass,
    resume_pass,
    start_pass,
)
from shared.services.arena_badge_writer import BadgeWriteCounts, apply_badge_awards
from shared.services.arena_badges import BADGE_RULES_VERSION, compute_badge_awards
from tests.shared.test_arena_new_badges_service import _new_problem, _new_user, _submit

pytestmark = pytest.mark.asyncio

_JUDGED = datetime(2026, 6, 22, 12, tzinfo=UTC)
_NOW = _JUDGED + timedelta(hours=2)


async def _state(session: AsyncSession) -> dict[str, object]:
    return dict((await session.execute(select(arena_badge_cycle_state))).mappings().one())


async def _accepted(session: AsyncSession, when: datetime = _JUDGED) -> str:
    user = await _new_user(session)
    await _submit(session, user, await _new_problem(session, user), Verdict.AC, when)
    return user


async def test_the_rules_version_is_pinned() -> None:
    """Changing it is deliberate: it abandons any pending paged pass on deploy.

    Bump BADGE_RULES_VERSION, and this value with it, whenever a derivation rule,
    threshold, time zone or anchor selection, the population SQL, a staged table,
    or the page or cursor order changes. This test only makes the bump visible in
    review; it cannot notice a change made without one.
    """
    assert BADGE_RULES_VERSION == 1


async def test_a_full_pass_leaves_the_watermark_at_its_now_not_the_newest_judgment(session: AsyncSession) -> None:
    await _accepted(session)
    await compute_badge_awards(session, full_reconcile=True, now=_NOW)
    state = await _state(session)
    assert as_utc(state["last_processed_at"]) == _NOW
    assert as_utc(state["last_reconciled_at"]) == _NOW


async def test_a_full_pass_never_moves_the_watermark_back(session: AsyncSession) -> None:
    await load_state_for_update(session, _NOW)
    ahead = _NOW + timedelta(minutes=5)
    await session.execute(update(arena_badge_cycle_state).values(last_processed_at=ahead))
    await compute_badge_awards(session, full_reconcile=True, now=_NOW)
    assert as_utc((await _state(session))["last_processed_at"]) == ahead


async def test_a_full_pass_on_an_empty_database_completes(session: AsyncSession) -> None:
    assert await compute_badge_awards(session, full_reconcile=True, now=_NOW) == 0
    state = await _state(session)
    assert (as_utc(state["last_reconciled_at"]), as_utc(state["last_processed_at"])) == (_NOW, _NOW)


async def test_a_single_transaction_full_pass_supersedes_a_pending_paged_pass(session: AsyncSession) -> None:
    await load_state_for_update(session, _NOW)
    pending = await start_pass(session, now=_NOW - timedelta(hours=1), rules_version=BADGE_RULES_VERSION)
    await advance_pass(session, pending, cursor="u", page=BadgeWriteCounts(inserted=1), now=_NOW)
    await compute_badge_awards(session, full_reconcile=True, now=_NOW)
    state = await _state(session)
    assert all(state[name] is None for name in BADGE_PASS_COLUMNS)
    assert as_utc(state["last_reconciled_at"]) == _NOW


async def test_an_incremental_pass_holds_the_watermark_while_a_paged_pass_is_pending(session: AsyncSession) -> None:
    await load_state_for_update(session, _NOW)
    pending = await start_pass(session, now=_NOW, rules_version=BADGE_RULES_VERSION)
    await _accepted(session, _NOW + timedelta(minutes=1))
    assert await compute_badge_awards(session, full_reconcile=False, now=_NOW + timedelta(minutes=2)) > 0
    state = await _state(session)
    assert state["last_processed_at"] is None, "the incremental inserted but did not advance"
    assert state["pass_id"] == pending.pass_id, "and the pending pass is untouched"

    await abandon_pass(session, now=_NOW)
    await compute_badge_awards(session, full_reconcile=False, now=_NOW + timedelta(minutes=3))
    assert as_utc((await _state(session))["last_processed_at"]) == _NOW + timedelta(minutes=1)


async def test_a_paged_pass_records_its_progress_and_clears_it_on_completion(session: AsyncSession) -> None:
    await load_state_for_update(session, _NOW)
    started = await start_pass(session, now=_NOW, rules_version=7)
    assert pending_pass(await load_state_for_update(session, _NOW)) == started
    assert (started.cursor, started.batches, started.attempts) == (None, 0, 1)

    first = await advance_pass(session, started, cursor="a", page=BadgeWriteCounts(2, 1, 0, 2), now=_NOW)
    second = await advance_pass(session, first, cursor="m", page=BadgeWriteCounts(1, 0, 3, 1), now=_NOW)
    resumed = await resume_pass(session, second, now=_NOW + timedelta(hours=1))
    stored = pending_pass(await load_state_for_update(session, _NOW))
    assert stored == resumed
    assert (stored.cursor, stored.batches, stored.attempts, stored.now) == ("m", 2, 2, _NOW)
    assert stored.counts == BadgeWriteCounts(inserted=3, reanchored=1, revoked=3, notified=3)

    later = _NOW + timedelta(hours=2)
    await complete_owned_pass(session, await load_state_for_update(session, later), stored, now=later)
    state = await _state(session)
    assert all(state[name] is None for name in BADGE_PASS_COLUMNS)
    assert as_utc(state["last_reconciled_at"]) == _NOW, "the schedule counts from the pass's logical instant"
    assert as_utc(state["last_processed_at"]) == _NOW, "the watermark stops at the pass's start"


async def test_completing_a_paged_pass_never_moves_the_watermark_back(session: AsyncSession) -> None:
    await load_state_for_update(session, _NOW)
    ahead = _NOW + timedelta(minutes=5)
    await session.execute(update(arena_badge_cycle_state).values(last_processed_at=ahead))
    pending = await start_pass(session, now=_NOW, rules_version=BADGE_RULES_VERSION)
    await complete_owned_pass(session, await load_state_for_update(session, _NOW), pending, now=_NOW)
    assert as_utc((await _state(session))["last_processed_at"]) == ahead


@pytest.mark.parametrize("full_reconcile", [False, True])
async def test_the_writer_counts_each_notified_user_once(session: AsyncSession, full_reconcile: bool) -> None:
    users = [await _new_user(session) for _ in range(2)]
    problem = await _new_problem(session, users[0])
    submissions = [await _submit(session, user, problem, Verdict.AC, _JUDGED) for user in users]
    desired = {
        (users[0], ArenaBadge.HELLO_WORLD): submissions[0],
        (users[0], ArenaBadge.ONE_SHOT): submissions[0],
        (users[1], ArenaBadge.HELLO_WORLD): submissions[1],
    }
    counts = await apply_badge_awards(session, desired, full_reconcile=full_reconcile)
    assert (counts.inserted, counts.notified) == (3, 2)
    again = await apply_badge_awards(session, desired, full_reconcile=full_reconcile)
    assert (again.inserted, again.notified) == (0, 0)
