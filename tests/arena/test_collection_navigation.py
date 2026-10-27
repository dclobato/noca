#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Collection path scope, legacy redirects, and stable canonical detail navigation."""

import html
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import _create_enabled_problem, _create_user, _login_token


async def test_legacy_list_redirect_preserves_all_supported_pairs(session: AsyncSession) -> None:
    """Legacy scope becomes a path while repeated categories and judge type survive."""
    app = collection_app(session)
    session.add(ArenaCollection(name="Event", slug="event"))
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(
            "/problems?collection=event&search=graph&category_slugs=a&category_slugs=b&language=pt&judge_type=interactive&sort_by=title_desc&page=2&back_collection_slug=wrong"
        )
        unknown = await client.get("/problems?collection=unknown")
        blank = await client.get("/problems?collection=")
    assert response.status_code == 302
    target = urlsplit(response.headers["location"])
    assert target.path == "/problems/c/event"
    assert parse_qs(target.query) == {
        "search": ["graph"],
        "category_slugs": ["a", "b"],
        "language": ["pt"],
        "judge_type": ["interactive"],
        "sort_by": ["title_desc"],
        "page": ["2"],
    }
    assert unknown.status_code == 404
    assert blank.status_code == 200


async def test_collection_path_fixed_scope_and_contextual_links(session: AsyncSession) -> None:
    """Path scope ignores tampered query scope, retains judge filter, and hides its column."""
    app = collection_app(session)
    owner = await _create_user(session, name="Author", email="collection-nav@example.org", role=ArenaRole.ARENA_JUDGE)
    one, other = (
        ArenaCollection(name="Event", slug="event", description="[Reference](https://example.org)"),
        ArenaCollection(name="Other", slug="other"),
    )
    session.add_all([one, other])
    await session.commit()
    inside = await _create_enabled_problem(
        session, owner, title="Inside interactive", validator_type=ProblemValidatorType.INTERACTIVE
    )
    inside.collection_id = one.id
    outside = await _create_enabled_problem(
        session, owner, title="Outside interactive", validator_type=ProblemValidatorType.INTERACTIVE
    )
    outside.collection_id = other.id
    standard = await _create_enabled_problem(session, owner, title="Inside standard")
    standard.collection_id = one.id
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/problems/c/event?collection=other&back_collection_slug=other&judge_type=interactive")
        global_page = await client.get("/problems")
        empty = await client.get("/problems/c/event?judge_type=checker")
        index = await client.get("/collections")
    assert page.status_code == 200
    assert (
        "Inside interactive" in page.text
        and "Outside interactive" not in page.text
        and "Inside standard" not in page.text
    )
    assert f"/problems/c/event/{inside.arena_number}?" in page.text
    assert "back_judge_type=interactive" in page.text
    assert 'name="collection"' not in page.text
    assert ">Collection</th>" not in page.text
    assert 'name="collection"' not in global_page.text
    assert ">Collection</th>" not in global_page.text
    assert 'data-noca-markdown-context="editorial"' in page.text
    assert empty.status_code == 200 and "No problems found." in empty.text
    assert '/problems/c/event"' in index.text


@pytest.mark.parametrize("change", ["rename", "move", "delete", "missing"])
async def test_stale_detail_redirect_preserves_query_after_access(session: AsyncSession, change: str) -> None:
    """Organization changes keep canonical URLs and preserve return fields and prefill."""
    app = collection_app(session)
    user = await _create_user(session, name="Reader", email="collection-stale@example.org", role=ArenaRole.ARENA_USER)
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.commit()
    problem = await _create_enabled_problem(session, user)
    problem.collection_id = collection.id
    await session.commit()
    path = f"/problems/c/event/{problem.arena_number}"
    cookies = {"arena_access_token": _login_token(app, user)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies) as client:
        valid = await client.get(path)
        canonical = await client.get(f"/problems/{problem.arena_number}")
        legacy = await client.get(f"/problems/{problem.arena_number}?back_collection_slug=event")
        if change == "rename":
            collection.slug = "renamed"
        elif change == "move":
            problem.collection_id = None
        elif change == "delete":
            await session.delete(collection)
        else:
            path = path.replace("event", "missing")
        await session.commit()
        stale = await client.get(
            path + "?back_page=4&back_search=x&back_category_slugs=a&back_language=en"
            "&back_sort_by=title_desc&back_judge_type=interactive&continue=anything"
        )
        landing = await client.get("/problems/c/event")
        problem.enabled = False
        await session.commit()
        # A reader without privileged ownership/history must not learn membership.
        problem.owner_id = (
            await _create_user(session, name="Other", email="collection-other@example.org", role=ArenaRole.ARENA_USER)
        ).id
        await session.commit()
        inaccessible = await client.get(path)
    assert valid.status_code == canonical.status_code == legacy.status_code == 200
    assert 'href="http://testserver/problems/c/event"' in canonical.text
    assert stale.status_code == 302
    assert urlsplit(stale.headers["location"]).path == f"/problems/{problem.arena_number}"
    assert parse_qs(urlsplit(stale.headers["location"]).query)["continue"] == ["anything"]
    state = parse_qs(urlsplit(stale.headers["location"]).query)
    assert state["back_sort_by"] == ["title_desc"]
    assert state.get("back_page", ["1"]) == (["4"] if change == "move" else ["1"])
    assert state.get("back_collection_slug") == (["event"] if change == "move" else None)
    if change in {"rename", "delete"}:
        assert landing.status_code == 404
    assert inaccessible.status_code == 404
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        guest = await client.get(path, headers={"Accept": "text/html"})
    assert guest.status_code == 303 and "/auth/login?next=" in guest.headers["location"]


async def test_collection_detail_back_and_sorted_search_neighbours(session: AsyncSession) -> None:
    """Two contextual hops retain all active scope and the original list position."""
    app = collection_app(session)
    user = await _create_user(session, name="Reader", email="collection-hops@example.org", role=ArenaRole.ARENA_USER)
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.commit()
    problems = [
        await _create_enabled_problem(session, user, title=title, validator_type=ProblemValidatorType.INTERACTIVE)
        for title in ["Graph Z", "Graph B", "Graph A", "Unrelated"]
    ]
    for problem in problems:
        problem.collection_id = collection.id
    await session.commit()
    query = (
        "back_search=Graph&back_sort_by=title_asc&back_page=2&back_language="
        "&back_judge_type=interactive&back_collection_slug=wrong&collection=wrong"
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, user)},
    ) as client:
        page = await client.get(f"/problems/c/event/{problems[2].arena_number}?{query}")
        hrefs = [html.unescape(link) for link in re.findall(r'href="([^"]+)"', page.text)]
        following = next(link for link in hrefs if f"/problems/c/event/{problems[1].arena_number}?" in link)
        back = next(link for link in hrefs if "/problems/c/event?" in link)
        next_page = await client.get(following)
        rendered_arrow = next(
            html.unescape(link)
            for link in re.findall(r'href="([^"]+)"', next_page.text)
            if f"/problems/c/event/{problems[0].arena_number}?" in link
        )
        collection.slug = "renamed-during-navigation"
        await session.commit()
        stale_arrow = await client.get(rendered_arrow)
        assert stale_arrow.status_code == 302
        assert urlsplit(stale_arrow.headers["location"]).path == f"/problems/{problems[0].arena_number}"
        redirect_state = parse_qs(urlsplit(stale_arrow.headers["location"]).query)
        original_state = parse_qs(urlsplit(rendered_arrow).query)
        original_state.pop("back_page", None)
        assert redirect_state == original_state

    assert page.status_code == next_page.status_code == 200
    assert parse_qs(urlsplit(back).query) == {
        "page": ["2"],
        "search": ["Graph"],
        "sort_by": ["title_asc"],
        "judge_type": ["interactive"],
    }
    assert f"/problems/c/event/{problems[0].arena_number}?" in next_page.text
    assert "wrong" not in following
