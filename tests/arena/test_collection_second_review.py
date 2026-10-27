#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Search defaults and bounded neighbour candidates from issue #336 review 3068."""

import html
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import problem_browse_service as browse
from shared.enumerations import ArenaRole
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import _create_problem_set, _create_user, _login_token
from tests.arena.test_problem_browse_service import _make_problem, _make_user


@pytest.mark.parametrize("sort,expected", [(None, "relevance"), ("invalid", "relevance"), ("number_asc", "number_asc")])
async def test_detail_search_default_matches_list(session: AsyncSession, sort: str | None, expected: str) -> None:
    """Bookmarks without a sort keep search relevance on Back and neighbour URLs."""
    app = collection_app(session)
    owner = await _create_user(session, name="Author", email="sort@example.org", role=ArenaRole.ARENA_JUDGE)
    problems = [await _make_problem(session, owner, title="Graph " + str(i)) for i in range(3)]
    await session.commit()
    params = {"back_search": "Graph"}
    if sort is not None:
        params["back_sort_by"] = sort
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, owner)},
    ) as client:
        response = await client.get(f"/problems/{problems[1].arena_number}", params=params)
    assert response.status_code == 200
    links = [urlsplit(html.unescape(link)) for link in re.findall(r'href="([^"]+)"', response.text)]
    back = next(link for link in links if link.path == "/problems" and "search=" in link.query)
    assert parse_qs(back.query)["sort_by"] == [expected]
    arrows = [
        link
        for link in links
        if link.path in {f"/problems/{problems[0].arena_number}", f"/problems/{problems[2].arena_number}"}
    ]
    assert arrows
    assert all(parse_qs(link.query)["back_sort_by"] == [expected] for link in arrows)


@pytest.mark.parametrize("sort", ["number_asc", "number_desc", "title_asc", "rating_desc", "solvers_asc", "relevance"])
async def test_search_neighbours_execute_one_statement(session: AsyncSession, sort: str) -> None:
    """Search runs once; nonnumeric windows start from filtered IDs plus the anchor."""
    owner = await _make_user(session, role=ArenaRole.ARENA_JUDGE)
    for number, title in [(10, "Graph A"), (20, "Outside"), (30, "Graph Z")]:
        problem = await _make_problem(session, owner, arena_number=number, title=title)
        if number == 20:
            problem.enabled = False
    await session.flush()
    assert session.bind is not None
    statements: list[str] = []

    def capture(
        connection: object, cursor: object, statement: str, parameters: object, context: object, many: bool
    ) -> None:
        """Capture actual SQL for the bounded catalogue operation."""
        statements.append(statement.upper())

    event.listen(session.bind.sync_engine, "before_cursor_execute", capture)
    try:
        previous, following = await browse.get_adjacent_problem_numbers(session, 20, search="Graph", sort_by=sort)
    finally:
        event.remove(session.bind.sync_engine, "before_cursor_execute", capture)
    assert len(statements) == 1
    assert {previous, following} - {None} <= {10, 30}
    if sort.startswith("number_"):
        assert (previous, following) == ((30, 10) if sort == "number_desc" else (10, 30))
        assert "MAX(CASE" in statements[0] and "MIN(CASE" in statements[0]
        assert "OVER (" not in statements[0]
    else:
        assert "UNION SELECT" in statements[0] and "OVER (" in statements[0]
        assert "IS NOT NULL OR" not in statements[0]
        assert ("LEFT OUTER JOIN FILTERED_NEIGHBOURS" in statements[0]) is (sort == "relevance")


async def test_moved_problem_keeps_existing_collection_for_back_and_neighbours(session: AsyncSession) -> None:
    """A moved problem remains anchored in its original collection's filtered list."""
    from arena.models.arena_problems import ArenaCollection

    app = collection_app(session)
    owner = await _create_user(session, name="Author", email="moved@example.org", role=ArenaRole.ARENA_JUDGE)
    origin = ArenaCollection(name="Origin", slug="origin")
    destination = ArenaCollection(name="Destination", slug="destination")
    session.add_all([origin, destination])
    await session.flush()
    for number in (10, 20, 25, 30):
        problem = await _make_problem(session, owner, arena_number=number, title="Graph " + str(number))
        problem.collection_id = origin.id if number in {10, 30} else destination.id
    await session.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, owner)},
    ) as client:
        redirect = await client.get(
            "/problems/c/origin/20?back_page=3&back_search=Graph&back_sort_by=number_asc"
            "&back_category_slugs=a&back_category_slugs=b&continue=source"
        )
        assert redirect.status_code == 302
        state = parse_qs(urlsplit(redirect.headers["location"]).query)
        assert state["back_collection_slug"] == ["origin"]
        assert state["back_page"] == ["3"]
        assert state["continue"] == ["source"]
        assert state["back_category_slugs"] == ["a", "b"]
        # No category restriction for the neighbour assertion; all other state survives.
        landing_url = re.sub(r"&back_category_slugs=[^&]*", "", redirect.headers["location"])
        landing = await client.get(landing_url)
        assert landing.status_code == 200
        links = [urlsplit(html.unescape(link)) for link in re.findall(r'href="([^"]+)"', landing.text)]
        back = next(link for link in links if link.path == "/problems" and "collection=origin" in link.query)
        assert parse_qs(back.query)["page"] == ["3"]
        for number in (10, 30):
            arrow = next(link for link in links if link.path == f"/problems/{number}")
            assert parse_qs(arrow.query)["back_collection_slug"] == ["origin"]
        assert not any(link.path == "/problems/25" for link in links)


async def test_deleted_origin_after_redirect_clears_canonical_outbound_state(session: AsyncSession) -> None:
    """A collection deleted between requests cannot leak a broken Back scope."""
    from arena.models.arena_problems import ArenaCollection

    app = collection_app(session)
    owner = await _create_user(session, name="Author", email="deleted-origin@example.org", role=ArenaRole.ARENA_JUDGE)
    origin = ArenaCollection(name="Origin", slug="origin")
    session.add(origin)
    await session.flush()
    for number in (10, 20, 30):
        await _make_problem(session, owner, arena_number=number, title="Graph " + str(number))
    await session.commit()
    await _create_problem_set(
        session, teacher=owner, name="Return", starts_on=datetime.now(UTC) + timedelta(days=3), deadline=None
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, owner)},
    ) as client:
        redirect = await client.get("/problems/c/origin/20?back_page=3&back_sort_by=title_asc&back_search=Graph")
        assert redirect.status_code == 302
        await session.delete(origin)
        await session.commit()
        landing = await client.get(redirect.headers["location"])
    assert landing.status_code == 200
    links = [urlsplit(html.unescape(link)) for link in re.findall(r'href="([^"]+)"', landing.text)]
    back = next(link for link in links if link.path == "/problems" and "search=" in link.query)
    assert parse_qs(back.query) == {"search": ["Graph"], "sort_by": ["title_asc"]}
    for number in (10, 30):
        arrow = next(link for link in links if link.path == f"/problems/{number}")
        assert "back_collection_slug" not in parse_qs(arrow.query)
        assert "back_page" not in parse_qs(arrow.query)
    assert re.search(r'name="back_collection_slug"\s+value=""', landing.text)
    assert 'name="back_page" value="1"' in landing.text
