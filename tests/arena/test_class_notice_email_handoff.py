#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Deadline and timestamp regressions for the class-notice email handoff."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from arena.services import class_notice_email_dispatcher as dispatcher
from shared.services.email_providers import EmailProviderError
from tests.arena.test_class_notice_email_dispatcher import FakeEmailService, _factory, _row, _seed


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["recover_until", "lease_expires_at"])
async def test_time_is_checked_again_after_lock_acquisition(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    """RT-07: a delayed lock response cannot permit an expired handoff."""
    await _seed(session)
    factory = _factory(engine)
    now = datetime.now(UTC)
    async with factory() as claiming:
        (claim,) = await dispatcher.claim_batch(claiming, worker_id="test", now=now)
        await claiming.commit()
    claim = replace(claim, **{bound: now + timedelta(seconds=10)})
    elapsed = 0.0
    monkeypatch.setattr(dispatcher, "time", SimpleNamespace(monotonic=lambda: elapsed))
    service = FakeEmailService()
    async with factory() as sending:
        scalar = sending.scalar

        async def delayed_scalar(*args: Any, **kwargs: Any) -> Any:
            """Advance time before returning the database's ownership response."""
            nonlocal elapsed
            result = await scalar(*args, **kwargs)
            elapsed = 20.0
            return result

        monkeypatch.setattr(sending, "scalar", delayed_scalar)
        outcome = await dispatcher.process_row(sending, claim, email_service=service, runtime=object(), now=now)

    assert outcome == "stale"
    assert service.calls == []
    assert (await _row(factory, claim.user_id))["attempts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True])
async def test_handoff_timestamps_include_lock_acquisition(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """RT-06: both enqueue time and retry backoff include time spent acquiring the lock."""
    await _seed(session)
    factory = _factory(engine)
    now = datetime.now(UTC)
    async with factory() as claiming:
        (claim,) = await dispatcher.claim_batch(claiming, worker_id="test", now=now)
        await claiming.commit()
    elapsed = 0.0
    monkeypatch.setattr(dispatcher, "time", SimpleNamespace(monotonic=lambda: elapsed))
    service = FakeEmailService()
    if refused:
        service.error = EmailProviderError("queue unavailable")
    send_email = service.send_email

    async def delayed_send(**kwargs: Any) -> SimpleNamespace:
        """Advance time while attempting the enqueue."""
        nonlocal elapsed
        elapsed += 3.0
        return await send_email(**kwargs)

    monkeypatch.setattr(service, "send_email", delayed_send)
    async with factory() as sending:
        scalar = sending.scalar

        async def delayed_scalar(*args: Any, **kwargs: Any) -> Any:
            """Advance time while acquiring the database lock."""
            nonlocal elapsed
            result = await scalar(*args, **kwargs)
            elapsed += 2.0
            return result

        monkeypatch.setattr(sending, "scalar", delayed_scalar)
        outcome = await dispatcher.process_row(sending, claim, email_service=service, runtime=object(), now=now)

    row = await _row(factory, claim.user_id)
    assert row["attempts"] == 1
    if refused:
        assert outcome == "outage"
        recorded = dispatcher._aware(row["next_attempt_at"])
        assert recorded == now + timedelta(seconds=5 + dispatcher.BACKOFF_BASE_SECONDS)
    else:
        assert outcome == "enqueued"
        assert dispatcher._aware(row["enqueued_at"]) == now + timedelta(seconds=5)
