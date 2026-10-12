#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Account activation limits compulsory notices while preserving voluntary history."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import user_service
from shared.db_schema import announcements
from shared.enumerations import AnnouncementDomain
from shared.services.announcement_acknowledgment_service import pending_required_announcement
from tests.arena.test_admin_categories import _create_arena_user, _login_token
from tests.arena.test_arena_announcement_acknowledgment import _BROWSER, _MODAL, _build_app, _ledger_size, _publish

_ACTIVATION = datetime(2026, 10, 1, 12, tzinfo=UTC)


async def _publish_at(session: AsyncSession, title: str, published_at: datetime) -> str:
    """Publish a mandatory Arena notice at a deterministic timestamp."""
    row = await _publish(session, title=title)
    await session.execute(update(announcements).where(announcements.c.id == row.id).values(published_at=published_at))
    await session.commit()
    return row.id


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [timedelta(hours=-1), timedelta(0), timedelta(microseconds=1)])
async def test_actual_activation_controls_the_modal_and_keeps_history_readable(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, offset: timedelta
) -> None:
    """HTML navigation uses effective activation, including notices published after creation."""
    app = _build_app(session)
    user = await _create_arena_user(session)
    user.created_at = _ACTIVATION - timedelta(days=1)
    await user_service.desativar_conta(user, session)
    notice_id = await _publish_at(session, "Activation boundary notice", _ACTIVATION + offset)
    web = await _publish(session, title="Web history", domain=AnnouncementDomain.WEB)
    monkeypatch.setattr(user_service, "_utcnow", lambda: _ACTIVATION)
    assert await user_service.ativar_conta_se_pronta(user, session)
    assert user.dta_ativacao_conta == _ACTIVATION
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        page = await client.get("/legal/terms", headers=_BROWSER)
        board = await client.get("/announcements", headers=_BROWSER)
        detail = await client.get(f"/announcements/{notice_id}", headers=_BROWSER)
        foreign_detail = await client.get(f"/announcements/{web.id}", headers=_BROWSER)

    for response in (page, board, detail):
        assert response.status_code == 200
        assert (_MODAL in response.text) is (offset > timedelta(0))
    assert "Activation boundary notice" in board.text
    assert "Activation boundary notice" in detail.text
    assert "Web history" not in board.text
    assert foreign_detail.status_code == 404
    assert await _ledger_size(session) == 0


@pytest.mark.asyncio
async def test_legacy_account_without_activation_can_consult_history_without_a_modal(session: AsyncSession) -> None:
    """Null activation never falls back to creation or first authenticated navigation."""
    app = _build_app(session)
    user = await _create_arena_user(session)
    assert user.dta_ativacao_conta is None
    old_id = await _publish_at(session, "Historical required notice", _ACTIVATION)
    await _publish(session, title="Recent required notice")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", _login_token(app, user))
        board = await client.get("/announcements", headers=_BROWSER)
        detail = await client.get(f"/announcements/{old_id}", headers=_BROWSER)

    for response in (board, detail):
        assert response.status_code == 200
        assert _MODAL not in response.text
        assert "Historical required notice" in response.text
    assert "Recent required notice" in board.text
    assert await _ledger_size(session) == 0


@pytest.mark.asyncio
async def test_reactivation_resets_the_cutoff_without_resetting_acknowledgments(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only notices after reactivation remain pending; repeated activation is a no-op."""
    app = _build_app(session)
    user = await _create_arena_user(session)
    user.dta_ativacao_conta = _ACTIVATION - timedelta(days=2)
    acknowledged_id = await _publish_at(session, "Already acknowledged", _ACTIVATION - timedelta(days=1))
    old_pending_id = await _publish_at(session, "Pending before suspension", _ACTIVATION - timedelta(hours=12))
    token = _login_token(app, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", token)
        response = await client.post(f"/announcements/{acknowledged_id}/acknowledge", data={"acknowledge": "on"})
        assert response.status_code == 303
        pending = await pending_required_announcement(session, user_id=user.id)
        assert pending is not None and pending.announcement.id == old_pending_id

        await user_service.desativar_conta(user, session)
        assert user.dta_ativacao_conta is None
        assert await pending_required_announcement(session, user_id=user.id) is None
        await _publish_at(session, "Published during suspension", _ACTIVATION - timedelta(hours=1))
        await _publish_at(session, "Exactly at reactivation", _ACTIVATION)
        monkeypatch.setattr(user_service, "_utcnow", lambda: _ACTIVATION)
        assert await user_service.ativar_conta_se_pronta(user, session)
        new_id = await _publish_at(session, "After reactivation", _ACTIVATION + timedelta(minutes=1))

        monkeypatch.setattr(user_service, "_utcnow", lambda: _ACTIVATION + timedelta(days=1))
        assert await user_service.ativar_conta(user, session)
        assert user.dta_ativacao_conta == _ACTIVATION
        await session.commit()
        assert await _ledger_size(session) == 1
        pending = await pending_required_announcement(session, user_id=user.id)
        assert pending is not None and pending.announcement.id == new_id
        assert pending.pending_total == 1

        page = await client.get("/legal/terms", headers=_BROWSER)
        assert page.status_code == 200
        assert _MODAL in page.text
        assert "After reactivation" in page.text
        assert "Pending before suspension" not in page.text
        response = await client.post(f"/announcements/{new_id}/acknowledge", data={"acknowledge": "on"})
        assert response.status_code == 303
        page = await client.get("/legal/terms", headers=_BROWSER)
        assert _MODAL not in page.text

    assert await _ledger_size(session) == 2
    assert await pending_required_announcement(session, user_id=user.id) is None
