#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Source column and ``source_*`` sorts of the public, collection and admin problem lists."""

from __future__ import annotations

from pathlib import Path

import pytest
from _admin_problem_app import build_admin_app, create_user, login_token
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection, ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from arena.services.problem_browse_service import get_adjacent_problem_numbers, list_enabled_problems_paginated
from shared.enumerations import ArenaRole
from tests.arena.test_arena_problem_detail_routes import _build_problem_detail_app, _create_enabled_problem
from tests.arena.test_problem_browse_service import _make_problem, _make_user

_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "arena" / "template"

# (number, source): mixed case to prove case-insensitivity, a shared source to
# exercise the number tiebreaker, and a NULL and a blank source that sort last.
_SOURCES = [
    (301, "beta Cup"),
    (302, None),
    (303, "Alpha Open"),
    (304, ""),
    (305, "alpha open"),
    (306, "Gamma"),
]
_ASC = [303, 305, 301, 306, 302, 304]
_DESC = [306, 301, 303, 305, 302, 304]


async def _sourced_problems(session: AsyncSession) -> tuple[ArenaUser, list[ArenaProblem]]:
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    problems = [
        await _make_problem(session, owner, arena_number=number, title=f"Src {number}", source=source)
        for number, source in _SOURCES
    ]
    await session.flush()
    return owner, problems


@pytest.mark.asyncio
@pytest.mark.parametrize(("sort_by", "expected"), [("source_asc", _ASC), ("source_desc", _DESC)])
async def test_public_list_sorts_by_source(session: AsyncSession, sort_by: str, expected: list[int]) -> None:
    """Case-insensitive order, number tiebreaker, and missing sources last both ways."""
    await _sourced_problems(session)

    pagination = await list_enabled_problems_paginated(session, page=1, sort_by=sort_by)

    assert [item.arena_number for item in pagination.items] == expected
    sources = {item.arena_number: item.source for item in pagination.items}
    assert sources[301] == "beta Cup"
    assert sources[302] is None


@pytest.mark.asyncio
async def test_collection_list_sorts_by_source(session: AsyncSession) -> None:
    """The collection catalogue shares the sort, narrowed to its own problems."""
    _owner, problems = await _sourced_problems(session)
    collection = ArenaCollection(name="Source Sort", slug="source-sort")
    session.add(collection)
    await session.flush()
    for problem in problems:
        if problem.arena_number in {301, 302, 305}:
            problem.collection_id = collection.id
    await session.flush()

    pagination = await list_enabled_problems_paginated(
        session, page=1, sort_by="source_asc", collection_id=collection.id
    )

    assert [item.arena_number for item in pagination.items] == [305, 301, 302]


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", ["source_asc", "source_desc"])
async def test_source_sort_neighbours_follow_the_list(session: AsyncSession, sort_by: str) -> None:
    """Prev/next navigation walks the same order the source-sorted list shows."""
    await _sourced_problems(session)
    numbers = [
        item.arena_number for item in (await list_enabled_problems_paginated(session, page=1, sort_by=sort_by)).items
    ]

    for index, number in enumerate(numbers):
        neighbours = await get_adjacent_problem_numbers(session, number, sort_by=sort_by)
        assert neighbours == (
            numbers[index - 1] if index else None,
            numbers[index + 1] if index + 1 < len(numbers) else None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("sort_by", "expected"), [("source_asc", _ASC), ("source_desc", _DESC)])
async def test_admin_list_sorts_by_source(session: AsyncSession, sort_by: str, expected: list[int]) -> None:
    """The admin list accepts the same sort keys and carries each row's source."""
    owner, _problems = await _sourced_problems(session)

    pagination = await admin_problem_service.list_problems_paginated(
        session, page=1, per_page=25, sort_by=sort_by, caller_id=owner.id, is_admin=False
    )

    assert [item.arena_number for item in pagination.items] == expected
    assert {item.arena_number: item.source for item in pagination.items}[303] == "Alpha Open"


@pytest.mark.asyncio
async def test_public_route_renders_the_sortable_source_column(session: AsyncSession) -> None:
    """``/problems`` shows the source, a dash when missing, and the active sort arrow."""
    app = _build_problem_detail_app(session)
    author = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    sourced = await _create_enabled_problem(session, author, title="Sourced Route")
    sourced.source = "Maratona SBC 2024"
    await _create_enabled_problem(session, author, title="Unsourced Route")
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        default = await client.get("/problems")
        ascending = await client.get("/problems", params={"sort_by": "source_asc"})

    assert default.status_code == 200
    assert "Maratona SBC 2024" in default.text
    assert "sort_by=source_asc" in default.text
    assert ascending.status_code == 200
    assert "sort_by=source_desc" in ascending.text
    assert ascending.text.index("Sourced Route") < ascending.text.index("Unsourced Route")


@pytest.mark.asyncio
async def test_admin_route_renders_the_sortable_source_column(session: AsyncSession) -> None:
    """``/admin/problems`` shows the source and toggles the source sort direction."""
    app = build_admin_app(session)
    judge = await create_user(session, email="source-col@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True)
    await _make_problem(session, judge, title="Admin Sourced", source="OBI 2023")
    await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, judge)},
    ) as client:
        response = await client.get("/admin/problems", params={"sort_by": "source_asc"})

    assert response.status_code == 200
    assert "OBI 2023" in response.text
    assert "sort_by=source_desc" in response.text


def _render_source(**context: object) -> str:
    environment = Environment(loader=FileSystemLoader(_TEMPLATE_DIR), autoescape=select_autoescape(["html"]))
    return environment.get_template("_partials/problem_source.html").render(**context)


def test_source_partial_truncates_by_default_and_escapes() -> None:
    """Truncated by default: clip class, full text in the title, escaped text."""
    rendered = _render_source(source="ACM ICPC <Latin America> Regional")

    assert "ACM ICPC &lt;Latin America&gt; Regional" in rendered
    assert "arena-problem-source--truncated" in rendered
    assert 'title="ACM ICPC &lt;Latin America&gt; Regional"' in rendered
    assert "—" in _render_source(source=None)
    assert "—" in _render_source(source="")


def test_source_partial_wraps_on_request() -> None:
    """``truncate_source=False`` drops the clip class and the redundant title."""
    rendered = _render_source(source="ACM ICPC Latin America Regional", truncate_source=False)

    assert "ACM ICPC Latin America Regional" in rendered
    assert "arena-problem-source--truncated" not in rendered
    assert "title=" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", ["title_asc", "title_desc", "rating_asc", "rating_desc"])
async def test_admin_list_breaks_ties_by_number(session: AsyncSession, sort_by: str) -> None:
    """Sharing ``sort_terms`` gives admin title and rating sorts the public tiebreaker.

    Equal titles and equal (missing) ratings must page deterministically, in
    number order, whichever direction is requested.
    """
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    for number in (313, 311, 312):
        await _make_problem(session, owner, arena_number=number, title="Same Title")
    await session.flush()

    pagination = await admin_problem_service.list_problems_paginated(
        session, page=1, per_page=25, sort_by=sort_by, caller_id=owner.id, is_admin=False
    )

    assert [item.arena_number for item in pagination.items] == [311, 312, 313]
