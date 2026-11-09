#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Backup snapshot isolation from the authentication transaction."""

import io
import json
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.web.test_inactive_contest_routes import _build_app, _login_uberadmin
from web.models.contest import Contest
from web.models.users import UberAdmin
from web.routes import uberadmin_contest_backup as routes


@pytest.mark.asyncio
async def test_backup_snapshot_starts_before_any_query(
    session: AsyncSession,
    stopped_contest: Contest,
    uberadmin: UberAdmin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authentication must not run queries in the export's snapshot session."""
    app, auth_service = _build_app(session)
    token = await _login_uberadmin(auth_service, session, uberadmin.username)
    prepare_snapshot = routes._prepare_export_snapshot
    snapshots: list[AsyncSession] = []

    async def require_fresh_transaction(export_session: AsyncSession) -> None:
        """Enforce PostgreSQL's ordering requirement even on the SQLite fixture."""
        assert not export_session.in_transaction()
        snapshots.append(export_session)
        await prepare_snapshot(export_session)

    monkeypatch.setattr(routes, "_prepare_export_snapshot", require_fresh_transaction)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("noca_access_token", token)
        response = await client.post(f"/uberadmin/contests/{stopped_contest.id}/export")

    assert len(snapshots) == 1
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert json.loads(archive.read("problems.json")) == []
        assert json.loads(archive.read("users.json")) == []
