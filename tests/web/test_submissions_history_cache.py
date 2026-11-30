#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""History generations, race fencing, outage behavior, and Web commit invalidation."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from shared.services.contest_report_cache import contest_report_generation_key, invalidate_contest_report_cache
from tests.web.test_contest_report_cache import _FakeValkey
from web.models import Contest, UberAdmin, User
from web.services import submissions_history_cache as cache
from web.services.history_cache_session import HistoryCacheSession


@pytest.fixture(autouse=True)
def _clear() -> None:
    """Keep generation-local results independent across scenarios."""
    cache._local.clear()


async def test_hits_generation_rotation_and_outage_bypass(
    session: AsyncSession,
    running_contest: Contest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached generation is reused; outage bypasses even the local cache."""
    valkey = _FakeValkey()
    build = AsyncMock(return_value={"rows": [], "totals": {"submissions": 1}})
    monkeypatch.setattr(cache, "build_submissions_history_data", build)
    assert await cache.get_submissions_history_data(session, running_contest, valkey) == build.return_value
    await cache.get_submissions_history_data(session, running_contest, valkey)
    assert build.await_count == 1
    assert any(":history:v6:" in key and ttl == 600 for key, value, ttl in valkey.writes)
    await invalidate_contest_report_cache(valkey, running_contest.id)
    await cache.get_submissions_history_data(session, running_contest, valkey)
    assert build.await_count == 2
    broken = AsyncMock()
    broken.get.side_effect = OSError("offline")
    await cache.get_submissions_history_data(session, running_contest, broken)
    assert build.await_count == 3
    # Shared data failure must bypass local cache even when generation remains readable.
    original_get = valkey.get

    async def get(key: str) -> str | None:
        if ":history:" in key:
            raise OSError("data unavailable")
        return await original_get(key)

    valkey.get = get
    await cache.get_submissions_history_data(session, running_contest, valkey)
    assert build.await_count == 4


async def test_racing_old_builder_does_not_publish_under_new_generation(
    session: AsyncSession,
    running_contest: Contest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mutation during rendering makes the old data key unreachable."""
    valkey = _FakeValkey()
    entered, release = asyncio.Event(), asyncio.Event()

    async def build(*args: object) -> dict:
        entered.set()
        await release.wait()
        return {"rows": [], "totals": {}}

    monkeypatch.setattr(cache, "build_submissions_history_data", build)
    task = asyncio.create_task(cache.get_submissions_history_data(session, running_contest, valkey))
    await entered.wait()
    await invalidate_contest_report_cache(valkey, running_contest.id)
    release.set()
    await task
    assert any(key.endswith(":initial") for key in valkey.values)
    new_generation = valkey.values[contest_report_generation_key(running_contest.id)]
    assert not any(key.endswith(":" + new_generation) for key in valkey.values)
    await cache.get_submissions_history_data(session, running_contest, valkey)
    assert any(key.endswith(":" + new_generation) for key in valkey.values)


@pytest.mark.parametrize("value", ['{"version":999,"data":{}}', "[]", "null", "broken"])
async def test_malformed_cache_rebuilds(value: str, session: AsyncSession, running_contest: Contest) -> None:
    """Bad envelopes never break an administrative export."""
    valkey = _FakeValkey()
    valkey.values[f"noca:web:contest-report:history:v6:{running_contest.id}:initial"] = value
    data = await cache.get_submissions_history_data(session, running_contest, valkey)
    assert data["rows"] == []


async def test_web_core_and_orm_commit_rotate_but_rollback_does_not(
    engine: AsyncEngine,
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
) -> None:
    """Identity changes invalidate history even without a scoreboard mutation."""
    await session.commit()
    valkey = _FakeValkey()
    async with HistoryCacheSession(engine, expire_on_commit=False) as tracked:
        tracked.info.update(history_valkey=valkey, history_slug=running_contest.login_slug)
        actor = await tracked.get(User, admin_user.id)
        actor.fullname = "Changed current name"
        await tracked.flush()
        assert not valkey.writes
        await tracked.commit()
        assert len(valkey.writes) == 1
        actor.fullname = "Rolled back"
        await tracked.flush()
        await tracked.rollback()
        assert len(valkey.writes) == 1
        await tracked.execute(update(User).where(User.id == admin_user.id).values(fullname="Core write"))
        await tracked.commit()
        assert len(valkey.writes) == 2


async def test_global_identity_commit_invalidates_each_contest(
    engine: AsyncEngine,
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    uberadmin: UberAdmin,
) -> None:
    """A global actor change cannot leave one contest's cached history behind."""
    await session.commit()
    valkey = _FakeValkey()
    async with HistoryCacheSession(engine, expire_on_commit=False) as tracked:
        tracked.info["history_valkey"] = valkey
        await tracked.execute(
            update(UberAdmin).where(UberAdmin.id == uberadmin.id).values(username="current-global-name")
        )
        await tracked.commit()
    assert contest_report_generation_key(running_contest.id) in valkey.values
    assert contest_report_generation_key(stopped_contest.id) in valkey.values
