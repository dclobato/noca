#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Service tests for the exact-match Source filter and its option list."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection, ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from arena.services.problem_catalogue_list_service import list_enabled_problems_paginated
from arena.services.problem_source_filter import (
    NO_SOURCE_FILTER,
    SourceFilterOptions,
    SourceOption,
    list_source_options,
    normalize_source_filter,
    source_select_choices,
)
from shared.enumerations import ArenaRole
from tests.arena.test_arena_problem_detail_routes import _create_enabled_problem, _create_user


async def _problem(
    session: AsyncSession,
    owner: ArenaUser,
    title: str,
    source: str | None,
    *,
    enabled: bool = True,
    retired: bool = False,
    collection_id: str | None = None,
) -> ArenaProblem:
    """Create a problem, then store ``source`` raw so legacy shapes can be tested."""
    problem = await _create_enabled_problem(session, owner, title=title)
    problem.source = source
    problem.enabled = enabled and not retired
    problem.retired_at = datetime.now(UTC) if retired else None
    problem.collection_id = collection_id
    await session.commit()
    return problem


async def _owner(session: AsyncSession, tag: str) -> ArenaUser:
    return await _create_user(
        session, name=f"Source {tag}", email=f"source-{tag}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )


async def _public_titles(session: AsyncSession, source: str, **filters: object) -> list[str]:
    page = await list_enabled_problems_paginated(
        session, page=1, per_page=100, source=normalize_source_filter(source), **filters
    )
    return sorted(item.title for item in page.items)


def test_normalize_trims_and_keeps_unknown_values() -> None:
    """Blank means no filter; any other value is trimmed and kept as given."""
    assert normalize_source_filter(None) == ""
    assert normalize_source_filter("   ") == ""
    assert normalize_source_filter("  OBI 2025 ") == "OBI 2025"
    assert normalize_source_filter("never stored") == "never stored"


@pytest.mark.asyncio
async def test_filter_is_exact_trimmed_and_case_sensitive(session: AsyncSession) -> None:
    """Only the exact trimmed source matches: no partial, no other case."""
    owner = await _owner(session, "exact")
    await _problem(session, owner, "Exact", "OBI")
    await _problem(session, owner, "Padded", "  OBI  ")
    await _problem(session, owner, "Longer", "OBI 2025")
    await _problem(session, owner, "Lower", "obi")
    await _problem(session, owner, "Nothing", None)

    assert await _public_titles(session, "OBI") == ["Exact", "Padded"]
    assert await _public_titles(session, "  OBI ") == ["Exact", "Padded"]
    assert await _public_titles(session, "OBI 2025") == ["Longer"]
    assert await _public_titles(session, "Obi") == []


@pytest.mark.asyncio
async def test_no_source_covers_null_and_blank(session: AsyncSession) -> None:
    """The sentinel selects NULL and whitespace-only sources, nothing else."""
    owner = await _owner(session, "none")
    await _problem(session, owner, "Null", None)
    await _problem(session, owner, "Empty", "")
    await _problem(session, owner, "Spaces", "   ")
    await _problem(session, owner, "Named", "ICPC")

    assert await _public_titles(session, NO_SOURCE_FILTER) == ["Empty", "Null", "Spaces"]


@pytest.mark.asyncio
async def test_unknown_and_overlong_values_list_nothing(session: AsyncSession) -> None:
    """A stale or impossible value filters to an empty list instead of failing."""
    owner = await _owner(session, "unknown")
    await _problem(session, owner, "Named", "ICPC")

    assert await _public_titles(session, "Not a source") == []
    assert await _public_titles(session, "x" * 300) == []
    assert await _public_titles(session, "") == ["Named"]


@pytest.mark.asyncio
async def test_filter_ands_with_the_collection_scope(session: AsyncSession) -> None:
    """Inside a collection only that collection's problems of the source remain."""
    owner = await _owner(session, "and")
    collection = ArenaCollection(name="Source Event", slug="source-event")
    session.add(collection)
    await session.commit()
    await _problem(session, owner, "Inside", "ICPC", collection_id=collection.id)
    await _problem(session, owner, "Outside", "ICPC")

    assert await _public_titles(session, "ICPC", collection_id=collection.id) == ["Inside"]


@pytest.mark.asyncio
async def test_public_options_skip_disabled_and_retired_and_match_totals(session: AsyncSession) -> None:
    """Public options count only enabled problems, and each count equals its filter total."""
    owner = await _owner(session, "public")
    await _problem(session, owner, "B1", "beta")
    await _problem(session, owner, "A1", "Alpha")
    await _problem(session, owner, "A2", " Alpha ")
    await _problem(session, owner, "A3 off", "Alpha", enabled=False)
    await _problem(session, owner, "Hidden", "Only disabled", enabled=False)
    await _problem(session, owner, "Gone", "Only retired", retired=True)
    await _problem(session, owner, "N1", None)

    options = await list_source_options(session, enabled_only=True)

    # Case-insensitive alphabetical order, as the source_asc sort uses.
    assert options.options == [SourceOption("Alpha", 2), SourceOption("beta", 1)]
    assert options.no_source_count == 1
    for option in options.options:
        assert len(await _public_titles(session, option.value)) == option.count
    assert len(await _public_titles(session, NO_SOURCE_FILTER)) == options.no_source_count


@pytest.mark.asyncio
async def test_collection_options_are_scoped(session: AsyncSession) -> None:
    """The collection page offers only sources found inside that collection."""
    owner = await _owner(session, "collection")
    collection = ArenaCollection(name="Scoped Event", slug="scoped-event")
    session.add(collection)
    await session.commit()
    await _problem(session, owner, "In", "Inside", collection_id=collection.id)
    await _problem(session, owner, "Out", "Outside")

    options = await list_source_options(session, enabled_only=True, collection_id=collection.id)

    assert options == SourceFilterOptions(options=[SourceOption("Inside", 1)], no_source_count=0)


@pytest.mark.asyncio
async def test_admin_options_cover_every_status_and_editor_sees_own(session: AsyncSession) -> None:
    """An admin sees sources of any status; an editor only those of their own problems."""
    editor = await _owner(session, "editor")
    other = await _owner(session, "other")
    await _problem(session, editor, "Mine", "Mine source", enabled=False)
    await _problem(session, other, "Theirs", "Their source", retired=True)

    admin_view = await list_source_options(session, enabled_only=False)
    editor_view = await list_source_options(session, enabled_only=False, owner_id=editor.id)

    assert [option.value for option in admin_view.options] == ["Mine source", "Their source"]
    assert [option.value for option in editor_view.options] == ["Mine source"]


@pytest.mark.asyncio
async def test_admin_list_filter_matches_the_public_contract(session: AsyncSession) -> None:
    """The admin list applies the same predicate, including the sentinel."""
    owner = await _owner(session, "admin-list")
    await _problem(session, owner, "Named", "ICPC", enabled=False)
    await _problem(session, owner, "Blank", "")

    async def titles(source: str) -> list[str]:
        page = await admin_problem_service.list_problems_paginated(
            session, page=1, per_page=50, source=source, caller_id=owner.id, is_admin=True
        )
        return sorted(item.title for item in page.items)

    assert await titles("ICPC") == ["Named"]
    assert await titles(NO_SOURCE_FILTER) == ["Blank"]
    assert await titles("IC") == []


def test_choices_hide_empty_no_source_and_echo_unknown_selection() -> None:
    """'No source' needs a count or a selection; an unoffered selection stays visible."""
    options = SourceFilterOptions(options=[SourceOption("ICPC", 3)], no_source_count=0)

    plain = source_select_choices(options, "")
    assert [(c.value, c.label, c.selected) for c in plain] == [("", "All sources", True), ("ICPC", "ICPC (3)", False)]

    stale = source_select_choices(options, "Old <b>")
    assert stale[-1].value == "Old <b>"
    assert stale[-1].label == "Old <b>"
    assert stale[-1].selected
    assert not stale[0].selected

    none_selected = source_select_choices(options, NO_SOURCE_FILTER)
    assert (none_selected[1].value, none_selected[1].label, none_selected[1].selected) == (
        NO_SOURCE_FILTER,
        "No source",
        True,
    )

    counted = source_select_choices(SourceFilterOptions(options=[], no_source_count=4), "")
    assert [(c.value, c.label) for c in counted] == [("", "All sources"), (NO_SOURCE_FILTER, "No source (4)")]
