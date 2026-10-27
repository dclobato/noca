#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real collection image processing, revisioned responses and protected mutations."""

import io
from base64 import b64decode
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.image_upload_limits import ARENA_LOGO_MAX_FILE_SIZE
from arena.models.arena_problems import ArenaCollection
from shared.enumerations import ArenaRole
from tests.arena.collection_test_helpers import collection_app, logo_bytes
from tests.arena.test_arena_problem_detail_routes import _create_user, _login_token


async def test_logo_lifecycle_independent_of_legacy_description(session: AsyncSession) -> None:
    """Crop/thumbnail images, retain old data on invalid upload, replace and clear."""
    app = collection_app(session)
    admin = await _create_user(session, name="Admin", email="collection-logo@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(name="Legacy", slug="legacy")
    session.add(collection)
    await session.commit()
    identity = collection.id
    original_revision = collection.updated_at
    path = f"/admin/collections/{identity}/logo"
    cookies = {"arena_access_token": _login_token(app, admin)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies) as client:
        saved = await client.post(path, files={"foto_cropada": ("logo.png", logo_bytes(), "image/png")})
        assert saved.status_code == 200 and saved.json()["ok"]
        assert "?v=" in saved.json()["logo_url"]
        row = (
            await session.execute(
                select(
                    ArenaCollection.logo_base64,
                    ArenaCollection.logo_thumbnail_base64,
                    ArenaCollection.updated_at,
                    ArenaCollection.description,
                ).where(ArenaCollection.id == identity)
            )
        ).one()
        assert row.description == "" and row.updated_at != original_revision
        assert Image.open(io.BytesIO(b64decode(row.logo_base64))).size == (80, 80)
        assert Image.open(io.BytesIO(b64decode(row.logo_thumbnail_base64))).size == (64, 64)
        invalid = await client.post(path, files={"foto_cropada": ("fake.png", b"invalid", "image/png")})
        assert invalid.status_code == 422
        unchanged = (
            await session.execute(
                select(ArenaCollection.logo_base64, ArenaCollection.updated_at).where(ArenaCollection.id == identity)
            )
        ).one()
        assert unchanged == (row.logo_base64, row.updated_at)
        replaced = await client.post(path, files={"foto_cropada": ("blue.png", logo_bytes(color="blue"), "image/png")})
        assert replaced.status_code == 200 and replaced.json()["logo_url"] != saved.json()["logo_url"]
        before_clear = (
            await session.execute(select(ArenaCollection.updated_at).where(ArenaCollection.id == identity))
        ).scalar_one()
        removed = await client.post(path, data={"remove_logo": "1"})
        assert removed.status_code == 200 and removed.json()["logo_url"] == ""
        cleared = (
            await session.execute(
                select(
                    ArenaCollection.logo_base64,
                    ArenaCollection.logo_thumbnail_base64,
                    ArenaCollection.logo_mime.is_not(None).label("has_logo"),
                    ArenaCollection.updated_at,
                ).where(ArenaCollection.id == identity)
            )
        ).one()
        assert cleared[:3] == (None, None, False) and cleared.updated_at != before_clear


async def test_logo_is_public_conditional_and_missing_is_404(session: AsyncSession) -> None:
    """Guest image reads use shared MIME/cache behavior and stable UUID identity."""
    app = collection_app(session)
    collection = ArenaCollection(name="Logo", slug="logo", logo_mime="image/png", logo_base64="aGVsbG8=")
    session.add(collection)
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        image = await client.get(f"/collections/{collection.id}/logo")
        cached = await client.get(
            f"/collections/{collection.id}/logo", headers={"If-None-Match": image.headers["etag"]}
        )
        missing = await client.get(f"/collections/{uuid4()}/logo")
        collection.logo_base64 = None
        collection.logo_mime = None
        await session.commit()
        absent = await client.get(f"/collections/{collection.id}/logo")
    assert image.status_code == 200 and image.content == b"hello"
    assert image.headers["content-type"] == "image/png"
    assert "public" in image.headers["cache-control"]
    assert cached.status_code == 304 and not cached.content
    assert missing.status_code == absent.status_code == 404


@pytest.mark.parametrize("role,expected", [(None, 401), (ArenaRole.ARENA_USER, 403), (ArenaRole.ARENA_JUDGE, 403)])
async def test_logo_mutation_requires_admin(session: AsyncSession, role: ArenaRole | None, expected: int) -> None:
    """Neither public logo access nor judge permissions grant mutation rights."""
    app = collection_app(session)
    cookies = {}
    if role:
        user = await _create_user(session, name="User", email="collection-permission@example.org", role=role)
        cookies = {"arena_access_token": _login_token(app, user)}
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies) as client:
        response = await client.post(
            f"/admin/collections/{collection.id}/logo",
            data={"remove_logo": "1"},
            headers={"Accept": "application/json"},
        )
    assert response.status_code == expected


async def test_logo_streaming_size_rule_rejects_before_mutation(session: AsyncSession) -> None:
    """Production multipart protection applies to collection uploads too."""
    app = collection_app(session)
    admin = await _create_user(session, name="Admin", email="collection-size@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        response = await client.post(
            f"/admin/collections/{collection.id}/logo",
            files={"foto_cropada": ("huge.png", b"x" * (ARENA_LOGO_MAX_FILE_SIZE + 1), "image/png")},
            headers={"Accept": "application/json"},
        )
    assert response.status_code == 413
    await session.refresh(collection)
    assert not collection.has_logo
