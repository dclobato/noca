#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Scoreboard phase, policy, and result generations cannot share stale data."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from valkey.asyncio import Valkey

from shared.services.scoreboard_cache import scoreboard_final_key, scoreboard_frozen_key
from shared.services.scoreboard_projection import ScoreboardSnapshot
from web.models.contest import Contest
from web.services.scoreboard import ScoreboardService

pytestmark = pytest.mark.asyncio


def _snapshot(contest: Contest, label: str) -> ScoreboardSnapshot:
    """Give each computation a distinguishable payload."""
    return ScoreboardSnapshot(contest.id, label, contest.is_scoreboard_frozen, [], [], [])


async def test_live_cache_cannot_cross_freeze_and_legacy_frozen_key_is_ignored(
    session: AsyncSession,
    running_contest: Contest,
    valkey_client: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warm public cache is replaced at the boundary without explicit invalidation."""
    now = datetime.now(UTC)
    running_contest.start_time = now - timedelta(minutes=1)
    running_contest.stop_updating_scoreboard = 2
    service = ScoreboardService()
    compute = AsyncMock(side_effect=[_snapshot(running_contest, "live"), _snapshot(running_contest, "frozen")])
    monkeypatch.setattr(service, "compute_standings", compute)
    first = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    await valkey_client.set(scoreboard_frozen_key(running_contest.id), "obsolete")
    # Advancing the contest clock crosses the boundary while leaving all policy
    # fields unchanged, including the policy fingerprint.
    import web.models.contest as contest_module

    monkeypatch.setattr(contest_module, "_match_datetime_kind", lambda start: now + timedelta(minutes=2))
    second = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    assert (first.generated_at, second.generated_at) == ("live", "frozen")
    assert compute.await_count == 2


async def test_frozen_pre_freeze_results_can_settle_and_policy_changes_recompute(
    session: AsyncSession,
    running_contest: Contest,
    valkey_client: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Result invalidation and policy changes each make old snapshots unreachable."""
    running_contest.stop_updating_scoreboard = 0
    service = ScoreboardService()
    compute = AsyncMock(
        side_effect=[_snapshot(running_contest, label) for label in ("pending", "accepted", "new-policy")]
    )
    monkeypatch.setattr(service, "compute_standings", compute)
    first = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    assert await service.get_cached_or_compute(running_contest, "public", session, valkey_client) == first
    await service.invalidate_cache(running_contest.id, valkey_client)
    second = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    running_contest.accept_pe = not running_contest.accept_pe
    third = await service.get_cached_or_compute(running_contest, "public", session, valkey_client)
    assert [snapshot.generated_at for snapshot in (first, second, third)] == ["pending", "accepted", "new-policy"]


async def test_released_final_cache_updates_after_a_correction(
    session: AsyncSession,
    stopped_contest: Contest,
    valkey_client: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Released results use the same invalidation generation and bounded TTL."""
    stopped_contest.release_scoreboard_after_end = True
    await valkey_client.set(scoreboard_final_key(stopped_contest.id), "obsolete")
    service = ScoreboardService()
    compute = AsyncMock(side_effect=[_snapshot(stopped_contest, "before"), _snapshot(stopped_contest, "corrected")])
    monkeypatch.setattr(service, "compute_standings", compute)
    first = await service.get_or_compute_final(stopped_contest, session, valkey_client)
    assert await service.get_or_compute_final(stopped_contest, session, valkey_client) == first
    await service.invalidate_cache(stopped_contest.id, valkey_client)
    second = await service.get_or_compute_final(stopped_contest, session, valkey_client)
    assert (first.generated_at, second.generated_at) == ("before", "corrected")
    assert second.is_frozen is False
    keys = [key async for key in valkey_client.scan_iter(match=f"scoreboard:v2:{stopped_contest.id}:final:*")]
    ttls = [await valkey_client.ttl(key) for key in keys]
    assert ttls and all(0 < ttl <= 5 for ttl in ttls)
