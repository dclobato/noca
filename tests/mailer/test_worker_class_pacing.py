#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-class pacing and deferral in the mailer worker (issue #293, RF-08/RT-08).

Contract: a job whose ``rate_key`` is at its per-minute limit is parked, not
attempted -- its age, TTL and requeue count stay intact, the global pace is not
spent and other jobs are still delivered; every real attempt (retries too)
spends the key's capacity, a denied one spends nothing; a parked job returns
when its window reopens, and is expired rather than delivered once its TTL has
passed; jobs without a ``rate_key`` follow only the global pace.
"""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

import pytest
import valkey.asyncio as aivalkey

import mailer.worker as worker
from mailer.reaper import handle_stale_job
from mailer.worker import process_job
from shared.queue_schema import MailJob, MailJobState
from shared.services.email_models import EmailMessage, EmailResult
from shared.services.email_providers import EmailProviderError, MockProvider
from shared.services.valkey_service import (
    QUEUE_MAIL_INFLIGHT_KEY,
    QUEUE_MAIL_JOB_HASH_PREFIX,
    QUEUE_MAIL_PENDING_KEY,
    ValkeyRuntime,
    dequeue_mail_job_id,
    enqueue_mail_job,
)
from shared.services.valkey_service.constants import QUEUE_MAIL_DEFERRED_KEY
from shared.services.valkey_service.mail_queue import (
    get_mail_job_state,
    promote_due_deferred,
    rate_counter_key,
)
from shared.services.valkey_service.queue_metrics import get_mail_queue_size_with_client

pytestmark = pytest.mark.asyncio


class _RefusingProvider(MockProvider):
    def __init__(self) -> None:
        super().__init__(log_emails=False)
        self.attempts = 0

    def send(self, message: EmailMessage) -> EmailResult:
        self.attempts += 1
        raise EmailProviderError("SMTP refused")


def _runtime(client: aivalkey.Valkey) -> ValkeyRuntime:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = client  # type: ignore[assignment]
    runtime._is_available = True
    return runtime


async def _queued(
    client: aivalkey.Valkey, *, rate_key: str | None, stable: bool = True, enqueued_at: float | None = None
) -> MailJob:
    message = EmailMessage(
        from_email="noreply@test.example",
        to_email=f"{uuid4().hex[:8]}@test.example",
        subject="Notice",
        text_body="body",
    )
    job = MailJob.from_message(
        message,
        actor_key=None,
        enqueued_at=enqueued_at or time.time(),
        job_id=f"announcement:{uuid4().hex}" if stable else None,
        rate_key=rate_key,
    )
    await enqueue_mail_job(client, job, ttl_seconds=3600)
    assert await dequeue_mail_job_id(client) == job.job_id
    return job


async def test_a_job_over_its_class_limit_is_deferred_without_spending_anything(
    valkey_client: aivalkey.Valkey,
) -> None:
    runtime, provider = _runtime(valkey_client), MockProvider(log_emails=False)
    first = await _queued(valkey_client, rate_key="class:1")
    second = await _queued(valkey_client, rate_key="class:1")

    assert await process_job(first.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1) is True
    assert await process_job(second.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1) is False

    assert len(provider.get_sent_emails()) == 1
    assert await valkey_client.zscore(QUEUE_MAIL_DEFERRED_KEY, second.job_id) is not None
    assert await valkey_client.lrange(QUEUE_MAIL_INFLIGHT_KEY, 0, -1) == []
    key = f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{second.job_id}"
    stored = await valkey_client.hgetall(key)
    assert float(stored["enqueued_at"]) == pytest.approx(second.enqueued_at)
    assert int(stored.get("requeue_count", "0")) == 0
    assert 3000 < await valkey_client.ttl(key) <= 3600
    assert await valkey_client.get(rate_counter_key("class:1")) == "1"  # the denied attempt cost nothing
    assert await get_mail_job_state(valkey_client, second.job_id) is MailJobState.DEFERRED
    assert await get_mail_queue_size_with_client(valkey_client) == 1  # deferred jobs stay visible as backlog


async def test_other_classes_and_unkeyed_jobs_still_flow(valkey_client: aivalkey.Valkey) -> None:
    runtime, provider = _runtime(valkey_client), MockProvider(log_emails=False)
    saturated = await _queued(valkey_client, rate_key="class:1")
    blocked = await _queued(valkey_client, rate_key="class:1")
    other_class = await _queued(valkey_client, rate_key="class:2")
    unkeyed = await _queued(valkey_client, rate_key=None, stable=False)

    outcomes = [
        await process_job(job.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1)
        for job in (saturated, blocked, other_class, unkeyed)
    ]

    assert outcomes == [True, False, True, True]
    assert len(provider.get_sent_emails()) == 3


async def test_a_deferred_job_returns_when_its_window_reopens(valkey_client: aivalkey.Valkey) -> None:
    runtime, provider = _runtime(valkey_client), MockProvider(log_emails=False)
    await process_job(
        (await _queued(valkey_client, rate_key="class:1")).job_id,
        runtime,
        provider,
        job_ttl_seconds=3600,
        class_max_per_minute=1,
    )
    parked = await _queued(valkey_client, rate_key="class:1")
    await process_job(parked.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1)

    assert await promote_due_deferred(runtime, now=time.time()) == (0, 0)  # not due: nothing moves
    assert await promote_due_deferred(runtime, now=time.time() + 120) == (1, 0)
    assert await get_mail_job_state(valkey_client, parked.job_id) is MailJobState.QUEUED
    await valkey_client.delete(rate_counter_key("class:1"))  # the window has passed
    assert await dequeue_mail_job_id(valkey_client) == parked.job_id
    assert await process_job(parked.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1) is True
    assert await get_mail_job_state(valkey_client, parked.job_id) is MailJobState.DELIVERED
    assert await valkey_client.zcard(QUEUE_MAIL_DEFERRED_KEY) == 0


async def test_a_deferred_job_whose_ttl_lapsed_is_expired_not_delivered(valkey_client: aivalkey.Valkey) -> None:
    runtime, provider = _runtime(valkey_client), MockProvider(log_emails=False)
    await process_job(
        (await _queued(valkey_client, rate_key="class:1")).job_id,
        runtime,
        provider,
        job_ttl_seconds=3600,
        class_max_per_minute=1,
    )
    parked = await _queued(valkey_client, rate_key="class:1")
    await process_job(parked.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=1)
    await valkey_client.delete(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{parked.job_id}")  # hash TTL elapsed

    assert await promote_due_deferred(runtime, now=time.time() + 120) == (0, 1)
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 0
    assert await get_mail_job_state(valkey_client, parked.job_id) is MailJobState.EXPIRED
    assert len(provider.get_sent_emails()) == 1


async def test_retries_spend_class_capacity_and_a_dropped_job_spends_none(valkey_client: aivalkey.Valkey) -> None:
    runtime, provider = _runtime(valkey_client), _RefusingProvider()
    logger = logging.getLogger("test-mailer")
    job = await _queued(valkey_client, rate_key="class:9")

    assert await process_job(job.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=2) is True
    assert await handle_stale_job(runtime, job.job_id, max_requeue_count=5, logger=logger) == "requeued"
    assert await dequeue_mail_job_id(valkey_client) == job.job_id
    assert await process_job(job.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=2) is True
    assert await handle_stale_job(runtime, job.job_id, max_requeue_count=5, logger=logger) == "requeued"
    assert await dequeue_mail_job_id(valkey_client) == job.job_id

    # Third real attempt of the same job in the minute: parked, no provider call, no new attempt.
    assert await process_job(job.job_id, runtime, provider, job_ttl_seconds=3600, class_max_per_minute=2) is False
    assert provider.attempts == 2
    assert await valkey_client.hget(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job.job_id}", "requeue_count") == "2"

    old = await _queued(valkey_client, rate_key="class:10", enqueued_at=time.time() - 7200)
    assert await process_job(old.job_id, runtime, MockProvider(log_emails=False), job_ttl_seconds=3600) is False
    assert await valkey_client.exists(rate_counter_key("class:10")) == 0


async def test_a_loop_with_only_deferred_jobs_idles_instead_of_spinning(
    valkey_client: aivalkey.Valkey, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(valkey_client)
    await valkey_client.zadd(QUEUE_MAIL_DEFERRED_KEY, {"announcement:later": time.time() + 600})
    calls = 0
    real_dequeue = worker.dequeue_mail_job_id

    async def _counting(target: object) -> str | None:
        nonlocal calls
        calls += 1
        return await real_dequeue(target)

    monkeypatch.setattr(worker, "dequeue_mail_job_id", _counting)
    stop_event = asyncio.Event()
    loop_task = asyncio.create_task(
        worker._dequeue_loop(runtime, MockProvider(log_emails=False), stop_event, worker.LivePauseFlag(), "w1")
    )

    await asyncio.sleep(0.6)
    stop_event.set()
    await asyncio.wait_for(loop_task, timeout=5)

    # One dequeue, then a wait of MAILER_POLL_INTERVAL_SECONDS (>= 0.5 s) -- not a hot loop.
    assert calls <= 2
