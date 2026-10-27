#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exact public boundaries and payload-free catalogue/admin/detail queries."""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies.access_control import _is_public_arena_path
from arena.models.arena_problems import ArenaCollection
from shared.enumerations import ArenaRole
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import _create_enabled_problem, _create_user, _login_token


@pytest.mark.parametrize("suffix", ["", "/42", "/", "/42/extra"])
async def test_collection_exact_public_path_and_trailing_responses(session: AsyncSession, suffix: str) -> None:
    """Only the exact landing path is guest-readable, with no slash normalization bypass."""
    app = collection_app(session)
    session.add(ArenaCollection(name="Event", slug="event"))
    await session.commit()
    path = "/problems/c/event" + suffix
    assert _is_public_arena_path(path) is (suffix == "")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(path, headers={"Accept": "text/html"}, follow_redirects=True)
    assert response.status_code == (200 if suffix in {"", "/42", "/"} else 404)
    if suffix in {"/42", "/"}:
        assert response.url.path == "/auth/login"
    elif suffix == "":
        assert response.url.path == path


@pytest.mark.parametrize("suffix", ["/", "/thumbnail", "/extra/more"])
async def test_logo_subpaths_are_protected(session: AsyncSession, suffix: str) -> None:
    """Broad prefix and trailing-slash redirects cannot expose subresources."""
    app = collection_app(session)
    path = f"/collections/{uuid4()}/logo" + suffix
    assert not _is_public_arena_path(path)
    assert not _is_public_arena_path("/collections/not-a-uuid/logo")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 303 and "/auth/login?next=" in response.headers["location"]


async def test_ordinary_views_never_read_payloads_in_fresh_sessions(session: AsyncSession) -> None:
    """Logo presence and revisions render without async lazy loads or image bytes."""
    app = collection_app(session)
    admin = await _create_user(session, name="Admin", email="collection-query@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(
        name="Event",
        slug="event",
        description="Description",
        logo_mime="image/png",
        logo_base64="large-payload",
        logo_thumbnail_base64="thumbnail-payload",
    )
    session.add(collection)
    await session.commit()
    problem = await _create_enabled_problem(session, admin)
    problem.collection_id = collection.id
    await session.commit()
    assert session.bind is not None
    statements: list[str] = []

    def record(
        connection: object, cursor: object, statement: str, parameters: object, context: object, executemany: bool
    ) -> None:
        """Record SQL actually sent to the database by view sessions."""
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(session.bind.sync_engine, "before_cursor_execute", record)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            cookies={"arena_access_token": _login_token(app, admin)},
        ) as client:
            for path in [
                "/problems",
                "/collections",
                "/problems/c/event",
                "/admin/collections",
                f"/admin/collections/{collection.id}/edit",
                f"/problems/{problem.arena_number}",
            ]:
                response = await client.get(path)
                assert response.status_code == 200, path
                assert not any(
                    "logo_base64" in sql.replace("logo_base64 IS NOT NULL", "") or "logo_thumbnail_base64" in sql
                    for sql in statements
                ), path
                statements.clear()
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", record)
