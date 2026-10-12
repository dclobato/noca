#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real PostgreSQL lock waits during a class-notice email handoff (RT-03/RT-07)."""

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from arena.services.admin_user_deletion_service import delete_account
from arena.services.class_notice_email_dispatcher import CLAIM_LEASE_SECONDS, ClaimedRow, process_row
from shared.db_schema.arena import arena_class_announcement_email_outbox as outbox
from tests.arena.class_board_helpers import publish
from tests.arena.class_board_postgres_fixtures import (  # noqa: F401 -- registers the fixtures
    World,
    postgres_engine_fixture,
    world_fixture,
)
from tests.arena.test_arena_class_notice_email_postgresql import _email
from tests.arena.test_class_notice_email_dispatcher import FakeEmailService


async def _claimed_email(world: World) -> ClaimedRow:
    """Create one publication and commit a claim scoped to this test's recipient."""
    (student,) = await world.students(1, enrolled=True)
    now = datetime.now(UTC)
    token = str(uuid.uuid4())
    lease_expires_at = now + timedelta(seconds=CLAIM_LEASE_SECONDS)
    async with world.session() as session:
        published = await publish(session, world.teacher, world.class_id, email=_email())
        result = await session.execute(
            update(outbox)
            .where(outbox.c.announcement_id == published.announcement.id, outbox.c.user_id == student.id)
            .values(state="claimed", claim_token=token, claimed_by="test", claim_expires_at=lease_expires_at)
            .returning(outbox)
        )
        row = result.mappings().one()
        await session.commit()
    return ClaimedRow(
        announcement_id=row["announcement_id"],
        user_id=row["user_id"],
        job_id=row["job_id"],
        rate_key=row["rate_key"],
        to_email=row["to_email"],
        to_name=row["to_name"],
        subject=row["subject"],
        text_body=row["text_body"],
        attempts=0,
        recover_until=row["recover_until"],
        lease_expires_at=lease_expires_at,
        token=token,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["recover_until", "lease_expires_at"])
async def test_lock_wait_stops_at_the_handoff_deadline(world: World, bound: str) -> None:
    """Cancel a blocked ownership check before enqueue, without another blocked write."""
    claim = await _claimed_email(world)
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=0.5)
    claim = replace(claim, **{bound: deadline})
    service = FakeEmailService()
    async with world.session() as session:
        await session.execute(
            update(outbox)
            .where(outbox.c.announcement_id == claim.announcement_id, outbox.c.user_id == claim.user_id)
            .values(recover_until=claim.recover_until, claim_expires_at=claim.lease_expires_at)
        )
        await session.commit()

    async def sending() -> str:
        """Process the claim and verify rollback restored a usable connection."""
        async with world.session() as session:
            outcome = await process_row(session, claim, email_service=service, runtime=object(), now=now)
            assert await session.scalar(select(1)) == 1
            return outcome

    async with world.session() as holder:
        await holder.execute(
            select(outbox)
            .where(outbox.c.announcement_id == claim.announcement_id, outbox.c.user_id == claim.user_id)
            .with_for_update()
        )
        task = asyncio.create_task(sending())
        try:
            # The holder stays locked until processing finishes: a retry UPDATE
            # after query cancellation would block here too.
            assert await asyncio.wait_for(task, timeout=5) == "stale"
            assert datetime.now(UTC) >= deadline
            assert service.calls == []
        finally:
            await holder.rollback()
            await asyncio.gather(task, return_exceptions=True)

    async with world.session() as session:
        row = (
            (
                await session.execute(
                    select(outbox).where(
                        outbox.c.announcement_id == claim.announcement_id, outbox.c.user_id == claim.user_id
                    )
                )
            )
            .mappings()
            .one()
        )
    assert row["state"] == "claimed" and row["claim_token"] == claim.token
    assert row["attempts"] == 0 and row["enqueued_at"] is None


@pytest.mark.asyncio
async def test_account_deletion_waits_for_the_handoff_commit(world: World) -> None:
    """An account's CASCADE cannot commit while its email handoff holds the row lock."""
    claim = await _claimed_email(world)
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedEmailService(FakeEmailService):
        """Keep the handoff open while deletion tries to cascade the outbox row."""

        async def send_email(self, **kwargs: Any) -> Any:
            """Wait until the test permits the enqueue to complete."""
            entered.set()
            await release.wait()
            return await super().send_email(**kwargs)

    service = PausedEmailService()

    async def sending() -> str:
        """Hold the outbox lock until the simulated enqueue is recorded."""
        async with world.session() as session:
            return await process_row(session, claim, email_service=service, runtime=object(), now=datetime.now(UTC))

    async def deleting() -> None:
        """Delete the actual account through its lifecycle service."""
        async with world.session() as session:
            await delete_account(session, admin_id=world.admin.id, user_id=claim.user_id)
            await session.commit()

    send_task = asyncio.create_task(sending())
    delete_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        delete_task = asyncio.create_task(deleting())
        await asyncio.sleep(0.3)
        assert not delete_task.done(), "deletion did not wait for the handoff"
        release.set()
        assert await asyncio.wait_for(send_task, timeout=5) == "enqueued"
        await asyncio.wait_for(delete_task, timeout=5)
    finally:
        release.set()
        await asyncio.gather(send_task, *([delete_task] if delete_task is not None else []), return_exceptions=True)

    assert len(service.calls) == 1
    async with world.session() as session:
        assert await session.scalar(select(outbox.c.user_id).where(outbox.c.user_id == claim.user_id)) is None
