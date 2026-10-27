#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Collection reference metadata boundaries, persistence, and legacy compatibility."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from arena.services import admin_collection_service as service
from shared.problem_statement_markdown import validate_editorial_content


async def test_metadata_round_trip_and_website_clearing(session: AsyncSession) -> None:
    """Store Markdown source and normalize optional reference URLs."""
    text = "[Event](https://example.org) ![Logo](https://example.org/logo.png)"
    item = await service.create_collection(
        session, name="Event", slug="event", description="  " + text + "  ", url=" https://example.org "
    )
    await session.commit()
    await session.refresh(item)
    assert (item.description, item.url) == (text, "https://example.org")
    await service.update_collection(session, item, name=item.name, slug=item.slug, description=text, url=" ")
    assert item.url is None
    assert not validate_editorial_content(item.description)


@pytest.mark.parametrize(
    "description", ["", "   ", "x" * 20_001, '<img src="https://example.org/a">', "[bad](javascript:alert(1))"]
)
async def test_invalid_description_is_field_error(session: AsyncSession, description: str) -> None:
    """Invalid content never creates a partial collection."""
    with pytest.raises(service.CollectionValidationError) as error:
        await service.create_collection(session, name="Event", slug="event", description=description)
    assert error.value.field == "description"


@pytest.mark.parametrize("size", [1, 20_000])
async def test_description_boundaries(session: AsyncSession, size: int) -> None:
    """Both inclusive description boundaries persist."""
    item = await service.create_collection(session, name="Event", slug="event", description="x" * size)
    assert len(item.description) == size


@pytest.mark.parametrize("url", ["https://example.org/" + "x" * 480, "http://example.org", ""])
async def test_valid_reference_url(session: AsyncSession, url: str) -> None:
    """Accept HTTP(S), exactly 500 characters, and clearing."""
    assert len(url) <= 500
    item = await service.create_collection(session, name="Event", slug="event", description="Event", url=url)
    assert item.url == (url or None)


@pytest.mark.parametrize("url", ["https://example.org/" + "x" * 481, "javascript:alert(1)", "ftp://example.org"])
async def test_invalid_reference_url(session: AsyncSession, url: str) -> None:
    """Reject URL overflow and disallowed schemes with the owning field."""
    with pytest.raises(service.CollectionValidationError) as error:
        await service.create_collection(session, name="Event", slug="event", description="Event", url=url)
    assert error.value.field == "url"


async def test_legacy_blank_requires_completion_on_name_only_save(session: AsyncSession) -> None:
    """Old collections browse, but any metadata save requires a description."""
    item = ArenaCollection(name="Old", slug="old")
    session.add(item)
    await session.flush()
    assert item.description == ""
    with pytest.raises(service.CollectionValidationError):
        await service.update_collection(session, item, name="Renamed", slug="old", description=item.description)
    assert item.name == "Old"
    await service.update_collection(session, item, name="Renamed", slug="old", description="Now documented")
    assert item.description == "Now documented"
