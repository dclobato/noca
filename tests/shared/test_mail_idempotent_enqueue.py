#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Idempotent enqueue, job state and recovery horizon of the mail queue (issue #293).

Contract (RT-06, RT-07): a caller-supplied job id is one logical job however
often, and however concurrently, it is enqueued -- including after the job
completed or its payload expired; a duplicate renews neither age nor TTL; the
job's state outlives its hash and ``None`` is never proof of delivery; an
unreachable Valkey is an error, not an answer; producers that pass no id are
unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

import pytest
import valkey.asyncio as aivalkey

from shared.queue_schema import MailJob, MailJobState
from shared.services.email_models import EmailMessage
from shared.services.email_service import EmailConfig, EmailService
from shared.services.valkey_service import (
    QUEUE_MAIL_JOB_HASH_PREFIX,
    QUEUE_MAIL_PENDING_KEY,
    ValkeyRuntime,
    complete_mail_job,
    dequeue_mail_job_id,
    enqueue_mail_job,
    requeue_stale_mail_job,
)
from shared.services.valkey_service.mail_queue import (
    MAIL_STATE_GRACE_SECONDS,
    MailQueueUnavailableError,
    get_mail_job_state,
    mail_state_horizon_seconds,
    state_key,
)

pytestmark = pytest.mark.asyncio


def _message() -> EmailMessage:
    return EmailMessage(
        from_email="noreply@test.example",
        to_email="someone@test.example",
        subject="Notice",
        text_body="body",
    )


def _job(job_id: str | None = None, *, enqueued_at: float | None = None, rate_key: str | None = None) -> MailJob:
    return MailJob.from_message(
        _message(), actor_key=None, enqueued_at=enqueued_at or time.time(), job_id=job_id, rate_key=rate_key
    )


def _stable_id() -> str:
    return f"announcement:{uuid4().hex}:user:7"


async def test_repeated_enqueue_keeps_one_logical_job(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()

    assert await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600) == "enqueued"
    assert await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600) == "duplicate"

    assert await valkey_client.lrange(QUEUE_MAIL_PENDING_KEY, 0, -1) == [job_id]
    assert await get_mail_job_state(valkey_client, job_id) is MailJobState.QUEUED


async def test_concurrent_enqueues_create_a_single_job(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()

    outcomes = await asyncio.gather(
        *(enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600) for _ in range(25))
    )

    assert sorted(outcomes) == ["duplicate"] * 24 + ["enqueued"]
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 1


async def test_a_duplicate_renews_neither_age_nor_ttl(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()
    first = _job(job_id, enqueued_at=time.time() - 500)
    await enqueue_mail_job(valkey_client, first, ttl_seconds=100)

    again = _job(job_id, enqueued_at=time.time())
    assert await enqueue_mail_job(valkey_client, again, ttl_seconds=3600) == "duplicate"

    key = f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}"
    assert float(await valkey_client.hget(key, "enqueued_at")) == pytest.approx(first.enqueued_at)
    assert 0 < await valkey_client.ttl(key) <= 100


async def test_a_completed_job_is_not_recreated_after_its_hash_is_gone(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()
    await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600)
    assert await dequeue_mail_job_id(valkey_client) == job_id
    await complete_mail_job(valkey_client, job_id, MailJobState.DELIVERED)

    assert await valkey_client.exists(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}") == 0
    assert await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600) == "duplicate"
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 0
    assert await get_mail_job_state(valkey_client, job_id) is MailJobState.DELIVERED


async def test_an_expired_hash_is_neither_delivery_nor_permission_to_resend(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()
    await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600)
    await valkey_client.delete(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}", QUEUE_MAIL_PENDING_KEY)

    assert await get_mail_job_state(valkey_client, job_id) is MailJobState.QUEUED
    assert await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600) == "duplicate"
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 0


async def test_unknown_ids_have_no_state(valkey_client: aivalkey.Valkey) -> None:
    assert await get_mail_job_state(valkey_client, _stable_id()) is None


async def test_terminal_state_is_never_overwritten(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()
    await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=3600)
    await complete_mail_job(valkey_client, job_id, MailJobState.DELIVERED)
    await complete_mail_job(valkey_client, job_id, MailJobState.EXPIRED)

    assert await get_mail_job_state(valkey_client, job_id) is MailJobState.DELIVERED


async def test_state_record_lives_for_the_documented_horizon(valkey_client: aivalkey.Valkey) -> None:
    job_id = _stable_id()
    await enqueue_mail_job(valkey_client, _job(job_id), ttl_seconds=120)

    horizon = mail_state_horizon_seconds(120)
    assert horizon == 120 + MAIL_STATE_GRACE_SECONDS
    assert horizon - 5 <= await valkey_client.ttl(state_key(job_id)) <= horizon


async def test_reaper_outcomes_are_recorded(valkey_client: aivalkey.Valkey) -> None:
    capped = _stable_id()
    await enqueue_mail_job(valkey_client, _job(capped), ttl_seconds=3600)
    await dequeue_mail_job_id(valkey_client)
    assert await requeue_stale_mail_job(valkey_client, capped, max_requeue_count=0) == "dropped"
    assert await get_mail_job_state(valkey_client, capped) is MailJobState.EXHAUSTED

    lapsed = _stable_id()
    await enqueue_mail_job(valkey_client, _job(lapsed), ttl_seconds=3600)
    await dequeue_mail_job_id(valkey_client)
    await valkey_client.delete(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{lapsed}")
    assert await requeue_stale_mail_job(valkey_client, lapsed, max_requeue_count=3) == "expired"
    assert await get_mail_job_state(valkey_client, lapsed) is MailJobState.EXPIRED


async def test_jobs_without_an_id_are_unchanged(valkey_client: aivalkey.Valkey) -> None:
    first, second = _job(), _job()
    assert first.job_id != second.job_id and not first.idempotent

    assert await enqueue_mail_job(valkey_client, first, ttl_seconds=3600) == "enqueued"
    assert await enqueue_mail_job(valkey_client, second, ttl_seconds=3600) == "enqueued"
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 2
    assert await valkey_client.exists(state_key(first.job_id)) == 0
    await complete_mail_job(valkey_client, first.job_id, MailJobState.DELIVERED)
    assert await get_mail_job_state(valkey_client, first.job_id) is None


@pytest.mark.parametrize("bad", ["", "has space", "x" * 129, "line\nbreak", "ü"])
async def test_malformed_job_ids_are_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="job_id"):
        _job(bad)


async def test_an_unreachable_valkey_is_an_error_not_an_answer() -> None:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)

    with pytest.raises(MailQueueUnavailableError):
        await runtime.enqueue_mail_job(_job(_stable_id()), ttl_seconds=60)
    with pytest.raises(MailQueueUnavailableError):
        await get_mail_job_state(runtime, _stable_id())


async def test_email_service_reports_a_deduplicated_send(valkey_client: aivalkey.Valkey) -> None:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = valkey_client  # type: ignore[assignment]
    runtime._is_available = True
    service = EmailService(EmailConfig(), logging.getLogger("test"), valkey_runtime=runtime)
    job_id = _stable_id()

    first = await service.send_email("a@test.example", subject="S", text_body="b", job_id=job_id, rate_key="class:1")
    again = await service.send_email("a@test.example", subject="S", text_body="b", job_id=job_id, rate_key="class:1")
    plain_1 = await service.send_email("a@test.example", subject="S", text_body="b")
    plain_2 = await service.send_email("a@test.example", subject="S", text_body="b")

    assert (first.message_id, first.deduplicated) == (job_id, False)
    assert (again.message_id, again.deduplicated) == (job_id, True)
    assert plain_1.message_id != plain_2.message_id and not (plain_1.deduplicated or plain_2.deduplicated)
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 3
    stored = await valkey_client.hgetall(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}")
    assert stored["rate_key"] == "class:1" and stored["idempotent"] == "true"
