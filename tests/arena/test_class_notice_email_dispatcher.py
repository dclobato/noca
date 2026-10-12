#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Dispatcher of the class-notice email outbox (issue #294).

Evidence for RT-06 (dispatch only after commit, claims between replicas and of
interrupted claims, stable job id, ``rate_key``/``actor_key=None``, recovery of
both crash boundaries, observable states) and RT-07 (an absent record never
proves delivery nor permits a resend). The shared queue is replaced by a fake
with its deduplication contract; the real queue is exercised in
``test_class_notice_email_queue_contract``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from arena.services import class_notice_email_dispatcher as dispatcher
from arena.services.arena_class_board_email_outbox_service import (
    RECOVERY_CAP_SECONDS,
    ClassNoticeEmail,
    OutboxState,
)
from arena.services.class_notice_email_dispatcher import (
    CLAIM_LEASE_SECONDS,
    claim_batch,
    process_row,
    prune_batch,
    reconcile_batch,
    run_cycle,
    run_dispatcher,
)
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from shared.db_schema.arena import arena_class_announcement_recipients
from shared.enumerations import ArenaRole
from shared.queue_schema import MailJobState
from shared.services.email_providers import EmailProviderError
from shared.services.valkey_service.mail_queue import (
    MAIL_STATE_GRACE_SECONDS,
    MailQueueUnavailableError,
    mail_state_horizon_seconds,
)
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients

TTL = 3600


class FakeEmailService:
    """Stands in for ``EmailService`` with the queue's deduplication contract."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.known: set[str] = set()
        self.error: Exception | None = None
        self.stall: float = 0.0

    async def send_email(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.stall:
            await asyncio.sleep(self.stall)
        if self.error is not None:
            raise self.error
        duplicate = kwargs["job_id"] in self.known
        self.known.add(kwargs["job_id"])
        return SimpleNamespace(success=True, deduplicated=duplicate)


def _factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _seed(session: AsyncSession, *, students: int = 1, ttl: int = TTL) -> tuple[str, list[str]]:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    members = [await make_user(session) for _ in range(students)]
    await enroll(session, teacher, class_id, *members)
    email = ClassNoticeEmail(
        interval_seconds=3600,
        class_name="Algorithms",
        notice_url_for=lambda announcement_id: f"https://arena.test/board/{announcement_id}",
        job_ttl_seconds=ttl,
    )
    published = await publish(session, teacher, class_id, email=email)
    await session.commit()
    return published.announcement.id, [member.id for member in members]


async def _row(factory: async_sessionmaker[AsyncSession], user_id: str) -> Any:
    async with factory() as session:
        return (await session.execute(select(outbox).where(outbox.c.user_id == user_id))).mappings().one()


async def _set(factory: async_sessionmaker[AsyncSession], user_id: str, **values: Any) -> None:
    async with factory() as session:
        await session.execute(update(outbox).where(outbox.c.user_id == user_id).values(**values))
        await session.commit()


def _patch_state(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    async def fake(_runtime: Any, job_id: str) -> MailJobState | None:
        value = answer(job_id) if callable(answer) else answer
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[no-any-return]

    monkeypatch.setattr(dispatcher, "get_mail_job_state", fake)


@pytest.fixture(autouse=True)
def _queue_reports_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default: the shared queue still holds every enqueued job; tests override it."""
    _patch_state(monkeypatch, MailJobState.QUEUED)


async def _cycle(factory: async_sessionmaker[AsyncSession], service: FakeEmailService, **kw: Any) -> Any:
    return await run_cycle(factory, email_service=service, runtime=object(), worker_id="w1", job_ttl_seconds=TTL, **kw)


@pytest.mark.asyncio
async def test_a_due_row_is_enqueued_with_the_stable_contract(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-06/RF-08: stable job id, class rate key, no budget actor, snapshot payload; enqueued is not delivered."""
    announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()

    stats = await _cycle(factory, service)

    (call,) = service.calls
    assert call["job_id"] == f"class-notice:{announcement_id}:{user_id}"
    assert call["rate_key"].startswith("class:") and call["actor_key"] is None
    assert call["subject"] == "[Algorithms] Notice" and "Body of the notice." in call["text_body"]
    row = await _row(factory, user_id)
    assert (row["state"], row["attempts"]) == (OutboxState.ENQUEUED.value, 1)
    assert row["enqueued_at"] is not None and row["completed_at"] is None
    assert (row["claim_token"], row["claimed_by"], row["claim_expires_at"]) == (None, None, None)
    assert stats.enqueued == 1


@pytest.mark.asyncio
async def test_nothing_is_dispatched_before_the_publication_commits(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-03/RT-06: an uncommitted publication is invisible to the dispatcher."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    await enroll(session, teacher, class_id, await make_user(session))
    await session.commit()
    email = ClassNoticeEmail(3600, "A", lambda announcement_id: f"https://arena.test/{announcement_id}", TTL)
    await publish(session, teacher, class_id, email=email)
    service = FakeEmailService()

    async with _factory(engine)() as other:
        # What a sweep would claim from: nothing is visible before the commit.
        assert (await other.execute(select(outbox.c.user_id))).all() == []
    assert service.calls == []

    await session.commit()
    await _cycle(_factory(engine), service)
    assert len(service.calls) == 1


@pytest.mark.asyncio
async def test_a_refusal_keeps_the_row_recoverable_and_releases_the_rest_of_the_batch(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """RT-06: Valkey unavailable leaves every row scheduled with the error recorded."""
    _announcement_id, users = await _seed(session, students=3)
    factory, service = _factory(engine), FakeEmailService()
    service.error = EmailProviderError("Mail queue unavailable: down")

    await _cycle(factory, service)

    assert len(service.calls) == 1
    rows = [await _row(factory, user_id) for user_id in users]
    assert {row["state"] for row in rows} == {OutboxState.SCHEDULED.value}
    assert sorted(row["attempts"] for row in rows) == [0, 0, 1]
    assert any("Mail queue unavailable" in (row["last_error"] or "") for row in rows)
    assert all(row["claim_token"] is None for row in rows)

    service.error = None
    later = datetime.now(UTC) + timedelta(seconds=dispatcher.BACKOFF_MAX_SECONDS + 1)
    await _cycle(factory, service, now=later)
    assert {(await _row(factory, user_id))["state"] for user_id in users} == {OutboxState.ENQUEUED.value}


@pytest.mark.asyncio
async def test_a_crash_between_enqueue_and_update_does_not_enqueue_twice(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """RT-06: the claim expires, the repeat is deduplicated and the row becomes enqueued."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    now = datetime.now(UTC)
    async with factory() as one:
        (claimed,) = await claim_batch(one, worker_id="crashed", now=now)
        await one.commit()
    await service.send_email(job_id=claimed.job_id)  # the enqueue happened; the process died before the update
    assert (await _row(factory, user_id))["state"] == OutboxState.CLAIMED.value

    soon = now + timedelta(seconds=CLAIM_LEASE_SECONDS - 1)
    await _cycle(factory, service, now=soon)
    assert len(service.calls) == 1, "a claim still inside its lease is left alone"

    after = now + timedelta(seconds=CLAIM_LEASE_SECONDS + 1)
    await _cycle(factory, service, now=after)

    assert len(service.calls) == 2 and len(service.known) == 1
    assert (await _row(factory, user_id))["state"] == OutboxState.ENQUEUED.value


@pytest.mark.asyncio
async def test_concurrent_dispatchers_claim_disjoint_rows(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-06: a row held by a live claim is not taken by another replica."""
    _announcement_id, users = await _seed(session, students=4)
    factory = _factory(engine)
    now = datetime.now(UTC)
    async with factory() as first:
        first_batch = await claim_batch(first, worker_id="a", now=now, limit=2)
        await first.commit()
    async with factory() as second:
        second_batch = await claim_batch(second, worker_id="b", now=now, limit=10)
        await second.commit()

    assert len(first_batch) == 2 and len(second_batch) == 2
    assert {row.user_id for row in first_batch}.isdisjoint({row.user_id for row in second_batch})
    assert {row.user_id for row in first_batch + second_batch} == set(users)


@pytest.mark.asyncio
async def test_a_worker_that_lost_its_lease_cannot_overwrite_the_new_owner(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """RT-06: every claimed write presents the owner token."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    now = datetime.now(UTC)
    async with factory() as one:
        (stale,) = await claim_batch(one, worker_id="slow", now=now)
        await one.commit()
    async with factory() as two:
        (current,) = await claim_batch(two, worker_id="fast", now=now + timedelta(seconds=CLAIM_LEASE_SECONDS + 5))
        await two.commit()
    assert stale.token != current.token

    async with factory() as one:
        outcome = await process_row(one, stale, email_service=service, runtime=object(), now=now)
    assert outcome == "stale"
    row = await _row(factory, user_id)
    assert (row["state"], row["claim_token"], row["claimed_by"]) == (
        OutboxState.CLAIMED.value,
        current.token,
        "fast",
    )

    async with factory() as two:
        assert await process_row(two, current, email_service=service, runtime=object(), now=now) == "enqueued"
    assert (await _row(factory, user_id))["state"] == OutboxState.ENQUEUED.value


@pytest.mark.asyncio
async def test_a_never_claimed_row_past_its_deadline_is_settled_and_not_enqueued(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RT-06/RT-07: unconfirmed outcome is observable and never re-sent."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    await _set(factory, user_id, recover_until=datetime.now(UTC) - timedelta(hours=1))
    _patch_state(monkeypatch, None)

    stats = await _cycle(factory, service)

    assert service.calls == [] and stats.settled == 1
    row = await _row(factory, user_id)
    assert (row["state"], row["completed_at"] is not None) == (OutboxState.DISPATCH_EXPIRED.value, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queue_state", "expected"),
    [
        (MailJobState.QUEUED, OutboxState.ENQUEUED),
        (MailJobState.DEFERRED, OutboxState.ENQUEUED),
        (MailJobState.DELIVERED, OutboxState.DELIVERED),
        (MailJobState.EXPIRED, OutboxState.EXPIRED),
        (MailJobState.EXHAUSTED, OutboxState.EXHAUSTED),
    ],
)
async def test_a_row_past_its_deadline_adopts_the_recorded_queue_state(
    session: AsyncSession,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    queue_state: MailJobState,
    expected: OutboxState,
) -> None:
    """RT-07: the earlier enqueue is found in the state record; hash absence is not consulted."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    await _set(factory, user_id, recover_until=datetime.now(UTC) - timedelta(minutes=1))
    _patch_state(monkeypatch, queue_state)

    await _cycle(factory, service)

    assert service.calls == []
    assert (await _row(factory, user_id))["state"] == expected.value


@pytest.mark.asyncio
async def test_an_unreadable_queue_leaves_an_expired_row_for_the_next_sweep(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    await _set(factory, user_id, recover_until=datetime.now(UTC) - timedelta(minutes=1))
    _patch_state(monkeypatch, MailQueueUnavailableError("down"))

    await _cycle(factory, service)

    row = await _row(factory, user_id)
    assert (row["state"], row["completed_at"]) == (OutboxState.SCHEDULED.value, None)
    assert "down" in row["last_error"]


@pytest.mark.asyncio
async def test_an_enqueue_call_that_stalls_past_the_lease_is_cancelled(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RT-06: a delayed call cannot execute after the recovery deadline."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    service.stall = 5.0
    monkeypatch.setattr(dispatcher, "CLAIM_LEASE_SECONDS", 0.05)

    await _cycle(factory, service)

    row = await _row(factory, user_id)
    assert row["state"] == OutboxState.SCHEDULED.value and "TimeoutError" in row["last_error"]
    assert service.known == set()


@pytest.mark.asyncio
async def test_the_shortest_supported_job_ttl_is_still_enqueued(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-07: a deadline shorter than the lease bounds the call; it does not forbid it."""
    _announcement_id, (user_id,) = await _seed(session, ttl=60)
    factory, service = _factory(engine), FakeEmailService()

    await _cycle(factory, service)

    assert len(service.calls) == 1
    assert (await _row(factory, user_id))["state"] == OutboxState.ENQUEUED.value


@pytest.mark.asyncio
async def test_a_slow_earlier_row_cannot_push_a_later_row_past_its_deadline(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RT-07: each row is judged at its own turn, not at the sweep's start."""
    _announcement_id, users = await _seed(session, students=2)
    factory, service = _factory(engine), FakeEmailService()
    first, second = users
    earlier = datetime.now(UTC) - timedelta(minutes=1)
    await _set(factory, first, next_attempt_at=earlier - timedelta(minutes=1))
    await _set(factory, second, next_attempt_at=earlier, recover_until=datetime.now(UTC) + timedelta(seconds=0.2))
    service.stall = 0.4
    _patch_state(monkeypatch, lambda job_id: None if job_id.endswith(second) else MailJobState.QUEUED)

    stats = await _cycle(factory, service)

    assert len(service.calls) == 1, "the second row was past its deadline and was not enqueued"
    assert stats.enqueued == 1 and stats.settled == 1
    assert (await _row(factory, first))["state"] == OutboxState.ENQUEUED.value
    assert (await _row(factory, second))["state"] == OutboxState.DISPATCH_EXPIRED.value


@pytest.mark.asyncio
async def test_a_row_removed_by_account_deletion_is_not_enqueued(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-03: the handoff re-checks the claim, so a cascaded row stops an already claimed email."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    async with factory() as one:
        (claimed,) = await claim_batch(one, worker_id="w", now=datetime.now(UTC))
        await one.commit()
    async with factory() as other:
        await other.execute(delete(outbox).where(outbox.c.user_id == user_id))
        await other.commit()

    async with factory() as two:
        outcome = await process_row(two, claimed, email_service=service, runtime=object(), now=datetime.now(UTC))

    assert outcome == "stale"
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queue_state", "expected"),
    [
        (MailJobState.QUEUED, OutboxState.ENQUEUED),
        (MailJobState.DELIVERED, OutboxState.DELIVERED),
        (MailJobState.REJECTED, OutboxState.REJECTED),
        (MailJobState.EXPIRED, OutboxState.EXPIRED),
        (MailJobState.EXHAUSTED, OutboxState.EXHAUSTED),
        (MailJobState.DISCARDED, OutboxState.DISCARDED),
        (None, OutboxState.LOST),
    ],
)
async def test_reconciliation_records_the_queue_outcome_and_never_assumes_delivery(
    session: AsyncSession,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    queue_state: MailJobState | None,
    expected: OutboxState,
) -> None:
    """RT-06/RT-07: lost means unconfirmed, not delivered, and is never re-sent."""
    _announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    _patch_state(monkeypatch, MailJobState.QUEUED)
    await _cycle(factory, service)
    assert (await _row(factory, user_id))["state"] == OutboxState.ENQUEUED.value

    _patch_state(monkeypatch, queue_state)
    await _cycle(factory, service, now=datetime.now(UTC) + timedelta(seconds=1))

    row = await _row(factory, user_id)
    assert row["state"] == expected.value
    assert (row["completed_at"] is not None) == expected.is_terminal
    assert len(service.calls) == 1, "reconciliation never enqueues"


@pytest.mark.asyncio
async def test_reconciliation_rotates_so_unchanged_rows_do_not_pin_the_batch(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _announcement_id, users = await _seed(session, students=5)
    factory = _factory(engine)
    async with factory() as one:
        await one.execute(update(outbox).values(state=OutboxState.ENQUEUED.value))
        await one.commit()
    seen: list[str] = []

    async def fake(_runtime: Any, job_id: str) -> MailJobState:
        seen.append(job_id)
        return MailJobState.QUEUED

    monkeypatch.setattr(dispatcher, "get_mail_job_state", fake)
    now = datetime.now(UTC)
    for tick in range(3):
        async with factory() as one:
            await reconcile_batch(one, runtime=object(), now=now + timedelta(seconds=tick), limit=2)

    assert len(set(seen)) == 5 and len(users) == 5


@pytest.mark.asyncio
async def test_prune_removes_only_old_terminal_rows(session: AsyncSession, engine: AsyncEngine) -> None:
    """RT-02/RT-06: non-terminal rows, notices and recipients are never pruned."""
    announcement_id, users = await _seed(session, students=3)
    factory = _factory(engine)
    now = datetime.now(UTC)
    horizon = timedelta(seconds=mail_state_horizon_seconds(TTL))
    old_done, fresh_done, pending = users
    await _set(factory, old_done, state=OutboxState.DELIVERED.value, completed_at=now - horizon - timedelta(hours=1))
    await _set(factory, fresh_done, state=OutboxState.DELIVERED.value, completed_at=now - horizon + timedelta(hours=1))
    await _set(factory, pending, state=OutboxState.ENQUEUED.value, created_at=now - 10 * horizon)

    async with factory() as one:
        assert await prune_batch(one, job_ttl_seconds=TTL, now=now) == 1

    async with factory() as one:
        remaining = {r["user_id"] for r in (await one.execute(select(outbox))).mappings()}
        assert remaining == {fresh_done, pending}
        assert set(await recipients(one, announcement_id)) == set(users)


@pytest.mark.asyncio
async def test_email_never_touches_reading_or_acknowledgment(session: AsyncSession, engine: AsyncEngine) -> None:
    """RF-07: sending, failing and expiring change no first view or acknowledgment."""
    announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    before = dict((await recipients(session, announcement_id))[user_id])

    await _cycle(factory, service)
    service.error = EmailProviderError("x")
    await _set(factory, user_id, state=OutboxState.SCHEDULED.value, attempts=0)
    await _cycle(factory, service)

    async with factory() as one:
        after = (
            (
                await one.execute(
                    select(arena_class_announcement_recipients).where(
                        arena_class_announcement_recipients.c.announcement_id == announcement_id
                    )
                )
            )
            .mappings()
            .one()
        )
    assert (after["first_viewed_at"], after["acknowledged_at"]) == (None, None)
    assert dict(after) == before


@pytest.mark.asyncio
async def test_the_loop_sweeps_at_startup_on_wakeup_and_stops(session: AsyncSession, engine: AsyncEngine) -> None:
    announcement_id, (user_id,) = await _seed(session)
    factory, service = _factory(engine), FakeEmailService()
    wake, stop = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(
        run_dispatcher(
            factory,
            email_service=service,  # type: ignore[arg-type]
            runtime=object(),
            worker_id="w",
            job_ttl_seconds=TTL,
            wake_event=wake,
            stop_event=stop,
            logger=logging.getLogger("test"),
            poll_interval_seconds=30,
        )
    )
    for _ in range(100):
        if service.calls:
            break
        await asyncio.sleep(0.02)
    assert len(service.calls) == 1 and announcement_id

    async with factory() as one:
        await one.execute(update(outbox).where(outbox.c.user_id == user_id).values(state="scheduled"))
        await one.commit()
    wake.set()
    for _ in range(100):
        if len(service.calls) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(service.calls) == 2

    stop.set()
    await asyncio.wait_for(task, timeout=5)


def test_the_recovery_deadline_leaves_a_wide_margin_before_the_queue_forgets_a_job() -> None:
    """RT-06: pins the coupling to the shared queue's state grace."""
    assert RECOVERY_CAP_SECONDS == MAIL_STATE_GRACE_SECONDS // 2
    assert MAIL_STATE_GRACE_SECONDS - RECOVERY_CAP_SECONDS >= 12 * 3600
    assert CLAIM_LEASE_SECONDS * 10 < MAIL_STATE_GRACE_SECONDS - RECOVERY_CAP_SECONDS
