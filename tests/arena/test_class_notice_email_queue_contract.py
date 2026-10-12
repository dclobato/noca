#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena outbox against the real shared mail queue (issue #294, RT-06, RT-07).

Publication -> outbox -> dispatcher -> the real ``EmailService`` and the
Valkey scripts of issue #293. Shows what Arena actually supplies to the shared
contract: the stable job id, ``rate_key = class:<id>``, no budget actor, the
stored snapshot, deduplication across a crash and after the job hash is gone,
and a queue that cannot be reached.
"""

from __future__ import annotations

import logging

import pytest
import valkey.asyncio as aivalkey
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from arena.services.arena_class_board_email_outbox_service import ClassNoticeEmail, OutboxState
from arena.services.class_notice_email_dispatcher import run_cycle
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from shared.enumerations import ArenaRole
from shared.queue_schema import MailJobState
from shared.services.email_service import EmailConfig, EmailService
from shared.services.valkey_service import (
    QUEUE_MAIL_JOB_HASH_PREFIX,
    QUEUE_MAIL_PENDING_KEY,
    ValkeyRuntime,
    complete_mail_job,
    dequeue_mail_job_id,
)
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish

TTL = 3600


def _service(valkey_client: aivalkey.Valkey, *, available: bool = True) -> tuple[EmailService, ValkeyRuntime]:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = valkey_client if available else None  # type: ignore[assignment]
    runtime._is_available = available
    runtime._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    return EmailService(EmailConfig(), logging.getLogger("test"), valkey_runtime=runtime), runtime


async def _publish(session: AsyncSession, *, role: ArenaRole = ArenaRole.ARENA_JUDGE) -> tuple[str, str, str]:
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    class_id = await make_class(session, teacher)
    student = await make_user(session, name="Alan")
    await enroll(session, teacher, class_id, student)
    publisher = teacher if role is ArenaRole.ARENA_JUDGE else await make_user(session, role)
    email = ClassNoticeEmail(3600, "Algorithms", lambda nid: f"https://arena.test/classes/c/board/{nid}", TTL)
    published = await publish(session, publisher, class_id, title="Exam room", body="Room **B2**.", email=email)
    await session.commit()
    return published.announcement.id, student.id, class_id


async def _run(engine: AsyncEngine, service: EmailService, runtime: ValkeyRuntime, **kw: object) -> None:
    await run_cycle(
        async_sessionmaker(engine, expire_on_commit=False),
        email_service=service,
        runtime=runtime,
        worker_id="w",
        job_ttl_seconds=TTL,
        **kw,  # type: ignore[arg-type]
    )


async def _state(engine: AsyncEngine, user_id: str) -> str:
    async with async_sessionmaker(engine)() as session:
        return str(await session.scalar(select(outbox.c.state).where(outbox.c.user_id == user_id)))


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN])
async def test_the_queued_job_carries_the_arena_contract(
    session: AsyncSession, engine: AsyncEngine, valkey_client: aivalkey.Valkey, role: ArenaRole
) -> None:
    """RF-08: stable id, class rate key, no budget actor (admin included), stored snapshot."""
    announcement_id, user_id, class_id = await _publish(session, role=role)
    service, runtime = _service(valkey_client)

    await _run(engine, service, runtime)

    job_id = f"class-notice:{announcement_id}:{user_id}"
    assert await valkey_client.lrange(QUEUE_MAIL_PENDING_KEY, 0, -1) == [job_id]
    job = await valkey_client.hgetall(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}")
    assert job["rate_key"] == f"class:{class_id}"
    assert "actor_key" not in job
    assert job["subject"] == "[Algorithms] Exam room"
    assert "Hello Alan," in job["text_body"] and "Room **B2**." in job["text_body"]
    assert f"https://arena.test/classes/c/board/{announcement_id}" in job["text_body"]
    assert await _state(engine, user_id) == OutboxState.ENQUEUED.value


@pytest.mark.asyncio
async def test_repeating_the_dispatch_keeps_one_job_even_after_the_job_hash_is_gone(
    session: AsyncSession, engine: AsyncEngine, valkey_client: aivalkey.Valkey
) -> None:
    """RT-06/RT-07: crash boundary and finished job; the shared state record answers, not the hash."""
    announcement_id, user_id, _class_id = await _publish(session)
    service, runtime = _service(valkey_client)
    await _run(engine, service, runtime)
    job_id = f"class-notice:{announcement_id}:{user_id}"

    # The enqueue happened but the outbox update was lost.
    async with async_sessionmaker(engine)() as other:
        await other.execute(update(outbox).where(outbox.c.user_id == user_id).values(state="scheduled"))
        await other.commit()
    await _run(engine, service, runtime)
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 1

    # The mailer delivered it and the job hash is gone; the row is (wrongly) scheduled again.
    assert await dequeue_mail_job_id(valkey_client) == job_id
    await complete_mail_job(valkey_client, job_id, MailJobState.DELIVERED)
    assert await valkey_client.exists(f"{QUEUE_MAIL_JOB_HASH_PREFIX}:{job_id}") == 0
    async with async_sessionmaker(engine)() as other:
        await other.execute(update(outbox).where(outbox.c.user_id == user_id).values(state="scheduled"))
        await other.commit()
    await _run(engine, service, runtime)

    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 0, "no second job was created"
    assert await _state(engine, user_id) == OutboxState.DELIVERED.value


@pytest.mark.asyncio
async def test_an_unreachable_queue_keeps_the_row_scheduled_with_the_error(
    session: AsyncSession, engine: AsyncEngine, valkey_client: aivalkey.Valkey
) -> None:
    """RT-06: Valkey unavailable is a failure to retry, never a drop."""
    _announcement_id, user_id, _class_id = await _publish(session)
    service, runtime = _service(valkey_client, available=False)

    await _run(engine, service, runtime)

    async with async_sessionmaker(engine)() as other:
        row = (await other.execute(select(outbox).where(outbox.c.user_id == user_id))).mappings().one()
    assert row["state"] == OutboxState.SCHEDULED.value and row["attempts"] == 1
    assert "unavailable" in row["last_error"].lower()
    assert await valkey_client.llen(QUEUE_MAIL_PENDING_KEY) == 0
