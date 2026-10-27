#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Logo availability is derived from payload metadata, including direct SQL writes."""

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from shared.db_schema.arena import arena_collections


async def test_presence_follows_direct_sql_writes_without_loading_payloads(session: AsyncSession) -> None:
    """Scripts cannot leave a stale presence flag, and templates still avoid blob reads."""
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.flush()
    identity = collection.id
    await session.commit()
    for payload, mime, expected in [
        ("aGVsbG8=", "image/png", True),
        (None, None, False),
    ]:
        await session.execute(
            arena_collections.update()
            .where(arena_collections.c.id == identity)
            .values(logo_base64=payload, logo_mime=mime)
        )
        await session.commit()
        session.expunge_all()
        loaded = await session.get(ArenaCollection, identity)
        assert loaded is not None and loaded.has_logo is expected
        assert {"logo_base64", "logo_thumbnail_base64"} <= inspect(loaded).unloaded
        with pytest.raises(InvalidRequestError):
            _ = loaded.logo_base64


@pytest.mark.parametrize("with_logo", [False, True])
async def test_metadata_flush_keeps_logo_presence_loaded(session: AsyncSession, with_logo: bool) -> None:
    """Metadata updates can immediately render identity without implicit async IO."""
    from arena.services.admin_collection_service import update_collection

    collection = ArenaCollection(
        name="Event",
        slug="event",
        description="Reference",
        logo_base64="aGVsbG8=" if with_logo else None,
        logo_mime="image/png" if with_logo else None,
    )
    session.add(collection)
    await session.commit()
    await update_collection(session, collection, name="Changed", slug="event", description="Updated")
    assert "has_logo" not in inspect(collection).expired_attributes
    assert collection.has_logo is with_logo
    await session.commit()
    assert collection.has_logo is with_logo


async def test_direct_orm_logo_edits_update_presence_without_refresh(session: AsyncSession) -> None:
    """MIME changes update presence immediately, with no hook or refresh query."""
    collection = ArenaCollection(name="Direct", slug="direct", logo_base64="aGVsbG8=", logo_mime="image/png")
    session.add(collection)
    await session.commit()
    identity = collection.id
    session.expunge_all()
    loaded = await session.get(ArenaCollection, identity)
    assert loaded is not None and loaded.has_logo is True
    assert "logo_base64" in inspect(loaded).unloaded
    loaded.logo_mime = None
    loaded.logo_base64 = None
    assert loaded.has_logo is False
    await session.flush()
    assert loaded.has_logo is False
    loaded.logo_base64 = "aGVsbG8="
    loaded.logo_mime = "image/png"
    assert loaded.has_logo is True
    await session.commit()
    assert loaded.has_logo is True


@pytest.mark.parametrize("payload,mime", [("aGVsbG8=", None), (None, "image/png")])
async def test_database_rejects_unpaired_logo_writes(
    session: AsyncSession, payload: str | None, mime: str | None
) -> None:
    """The database invariant applies to scripts and Core SQL as well as ORM saves."""
    collection = ArenaCollection(name="Invariant", slug="invariant")
    session.add(collection)
    await session.flush()
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                arena_collections.update()
                .where(arena_collections.c.id == collection.id)
                .values(logo_base64=payload, logo_mime=mime)
            )
