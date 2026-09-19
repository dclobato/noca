#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route and rendering tests for the admin AI-review requeue action.

Kept out of test_admin_dashboard_ai_usage.py, which is already long. The app
builder and row helpers are imported from there rather than duplicated, as other
admin test modules do.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.routes import admin_dashboard_ai_usage
from shared.db_schema.arena.arena_submissions import arena_submissions
from tests.arena.test_admin_dashboard_ai_usage import (
    _build_app,
    _insert_batch_job,
    _insert_consumption,
    _insert_submission,
    _make_user,
)


async def _audit_rows(session: AsyncSession) -> list[dict[str, str]]:
    """Return the metadata payload of every recorded Arena admin action."""
    from shared.db_schema import security_events

    result = await session.execute(
        sa.select(security_events.c.metadata)
        .where(
            security_events.c.module == "arena",
            security_events.c.event_type == "admin_action",
        )
        .order_by(security_events.c.id)
    )
    return [dict(payload or {}) for payload in result.scalars()]


async def _seed_failed_review(
    session: AsyncSession,
    *,
    local_status: str = "failed",
    credits: int = 5,
) -> tuple[ArenaUser, str]:
    """Create an owner and a submission whose AI review ended in local_status."""
    user = await _make_user(session, credits=credits)
    sub_id = await _insert_submission(session, user.id)
    await _insert_batch_job(session, sub_id, created_at=datetime.now(UTC), local_status=local_status)
    await _insert_consumption(session, user.id, submission_id=sub_id)
    return user, sub_id


@pytest.mark.asyncio
@pytest.mark.parametrize("local_status", ["failed", "expired"])
async def test_requeue_route_redirects_and_enqueues(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, local_status: str
) -> None:
    """A successful requeue answers 303 and publishes exactly one job."""
    user, sub_id = await _seed_failed_review(session, local_status=local_status)
    app = _build_app(session)
    enqueue = AsyncMock()
    monkeypatch.setattr(admin_dashboard_ai_usage, "enqueue_arena_ai_review_job", enqueue)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/admin/dashboard/ai-usage/{sub_id}/requeue", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/admin/dashboard/ai-usage")
    assert enqueue.await_count == 1
    published = enqueue.await_args.args[1]
    assert published.submission_id == sub_id
    assert published.use_platform_key is True
    assert await session.scalar(sa.select(arena_submissions.c.submit_to_ai).where(arena_submissions.c.id == sub_id))
    await session.refresh(user)
    assert user.ai_backend_credits == 5


@pytest.mark.asyncio
async def test_requeue_route_writes_an_audit_row(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit detail carries the owner and the batch status that made it eligible."""
    user, sub_id = await _seed_failed_review(session)
    app = _build_app(session)
    monkeypatch.setattr(admin_dashboard_ai_usage, "enqueue_arena_ai_review_job", AsyncMock())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(f"/admin/dashboard/ai-usage/{sub_id}/requeue", follow_redirects=False)

    rows = await _audit_rows(session)
    assert len(rows) == 1
    assert rows[0]["action"] == "requeue_ai_review"
    assert rows[0]["target_type"] == "arena_submission"
    assert rows[0]["target_id"] == sub_id
    assert f"owner={user.id}" in rows[0]["detail"]
    assert "previous_status=failed" in rows[0]["detail"]


@pytest.mark.asyncio
async def test_requeue_route_returns_403_for_non_admin(session: AsyncSession) -> None:
    """The requeue action is admin-only."""
    _, sub_id = await _seed_failed_review(session)
    app = _build_app(session, authorized=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/admin/dashboard/ai-usage/{sub_id}/requeue", follow_redirects=False)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_requeue_route_rejects_an_ineligible_submission(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled batch changes nothing: no enqueue and no audit row.

    The route rolls back on this path, so the credit assertion lives in
    tests/arena/test_admin_ai_requeue_service.py where the transaction survives.
    """
    _, sub_id = await _seed_failed_review(session, local_status="cancelled")
    app = _build_app(session)
    enqueue = AsyncMock()
    monkeypatch.setattr(admin_dashboard_ai_usage, "enqueue_arena_ai_review_job", enqueue)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/admin/dashboard/ai-usage/{sub_id}/requeue", follow_redirects=False)

    assert response.status_code == 303
    assert enqueue.await_count == 0
    assert await _audit_rows(session) == []


@pytest.mark.asyncio
async def test_requeue_route_preserves_filters_from_a_same_origin_referer(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin returns to the page they were looking at, filters intact."""
    _, sub_id = await _seed_failed_review(session)
    app = _build_app(session)
    monkeypatch.setattr(admin_dashboard_ai_usage, "enqueue_arena_ai_review_job", AsyncMock())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/admin/dashboard/ai-usage/{sub_id}/requeue",
            headers={"Referer": "http://test/admin/dashboard/ai-usage?page=2&search=ana"},
            follow_redirects=False,
        )

    assert response.headers["location"] == "/admin/dashboard/ai-usage?page=2&search=ana"


@pytest.mark.asyncio
async def test_requeue_route_ignores_a_cross_origin_referer(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign Referer falls back to the unfiltered list."""
    _, sub_id = await _seed_failed_review(session)
    app = _build_app(session)
    monkeypatch.setattr(admin_dashboard_ai_usage, "enqueue_arena_ai_review_job", AsyncMock())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/admin/dashboard/ai-usage/{sub_id}/requeue",
            headers={"Referer": "https://evil.example/steal"},
            follow_redirects=False,
        )

    assert response.headers["location"].endswith("/admin/dashboard/ai-usage")


@pytest.mark.asyncio
async def test_requeue_route_keeps_committed_state_when_the_publish_fails(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transport error must not undo the commit.

    It does not prove the queue rejected the job: the runtime buffers
    recoverable failures for replay, and an LPUSH may have landed before the
    client lost the response. Clearing submit_to_ai here would detach an
    accepted job from its database state. Flagged but unqueued is what the
    aiassistant reconciler is for, so the admin gets a warning and the row stays
    exactly as committed.
    """
    from valkey.exceptions import ValkeyError

    user, sub_id = await _seed_failed_review(session)
    app = _build_app(session)
    monkeypatch.setattr(
        admin_dashboard_ai_usage,
        "enqueue_arena_ai_review_job",
        AsyncMock(side_effect=ValkeyError("queue down")),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/admin/dashboard/ai-usage/{sub_id}/requeue", follow_redirects=False)

    assert response.status_code == 303
    assert await session.scalar(sa.select(arena_submissions.c.submit_to_ai).where(arena_submissions.c.id == sub_id))
    await session.refresh(user)
    assert user.ai_backend_credits == 5
    actions = [row["action"] for row in await _audit_rows(session)]
    assert actions == ["requeue_ai_review"]


@pytest.mark.asyncio
@pytest.mark.parametrize("local_status", ["failed", "expired"])
async def test_requeue_button_rendered_for_requeueable_rows(session: AsyncSession, local_status: str) -> None:
    """Failed and expired rows offer the action."""
    _, sub_id = await _seed_failed_review(session, local_status=local_status)
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/ai-usage")

    assert f"/admin/dashboard/ai-usage/{sub_id}/requeue" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("local_status", ["completed", "cancelled", "staged"])
async def test_requeue_button_absent_for_other_statuses(session: AsyncSession, local_status: str) -> None:
    """Only a failed or expired attempt is requeueable."""
    _, sub_id = await _seed_failed_review(session, local_status=local_status)
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/ai-usage")

    assert f"/admin/dashboard/ai-usage/{sub_id}/requeue" not in response.text


@pytest.mark.asyncio
async def test_requeue_in_flight_shows_pending_and_hides_the_button(session: AsyncSession) -> None:
    """The transitional state: a spent terminal batch row survives until the worker dequeues.

    Without the submit_to_ai check the row would still read Failed and still
    offer Requeue for a retry that is already on its way.
    """
    _, sub_id = await _seed_failed_review(session)
    await session.execute(
        sa.update(arena_submissions).where(arena_submissions.c.id == sub_id).values(submit_to_ai=True)
    )
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/ai-usage")

    assert f"/admin/dashboard/ai-usage/{sub_id}/requeue" not in response.text
    assert "badge bg-secondary&gt;Pending" in response.text or ">Pending<" in response.text
    assert ">Failed<" not in response.text


@pytest.mark.asyncio
async def test_ai_usage_table_has_an_actions_column(session: AsyncSession) -> None:
    """The header and the empty-state colspan both account for the new column."""
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/ai-usage")

    assert "Actions" in response.text
    assert 'colspan="7"' in response.text
