#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Collection catalogue parity for category/language/judge-type pagination."""

import html
import re
from urllib.parse import parse_qs, urlsplit

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCategory, ArenaCollection
from shared.db_schema.arena import arena_problem_category_map
from shared.enumerations import ArenaRole, ProblemValidatorType, StatementLanguage
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import _create_user, _login_token
from tests.arena.test_problem_browse_service import _make_problem


async def test_collection_page_two_preserves_all_filter_dimensions(session: AsyncSession) -> None:
    """A collection-scoped second page restores repeatable categories and all scalars."""
    app = collection_app(session)
    user = await _create_user(session, name="Reader", email="collection-pages@example.org", role=ArenaRole.ARENA_USER)
    collection = ArenaCollection(name="Event", slug="event")
    category = ArenaCategory(name="Graphs", slug="graphs")
    session.add_all([collection, category])
    await session.flush()
    for number in range(1, 28):
        problem = await _make_problem(
            session,
            user,
            arena_number=number,
            title=f"Graph {number:02}",
            validator_type=ProblemValidatorType.INTERACTIVE,
        )
        problem.collection_id = collection.id
        problem.statement_language = StatementLanguage.PT
        await session.execute(
            arena_problem_category_map.insert().values(problem_id=problem.id, category_id=category.id)
        )
    other_type = await _make_problem(session, user, arena_number=100, title="Graph standard")
    other_type.collection_id = collection.id
    await session.commit()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, user)},
    ) as client:
        page = await client.get(
            "/problems/c/event?search=Graph&category_slugs=graphs&category_slugs=unknown&language=pt&judge_type=interactive&sort_by=title_asc&page=2"
        )
        assert page.status_code == 200
        assert "Graph 26" in page.text and "Graph 27" in page.text
        assert "Graph 01" not in page.text and "Graph standard" not in page.text
        links = [html.unescape(value) for value in re.findall(r'href="([^"]+)"', page.text)]
        detail = next(value for value in links if "/problems/c/event/26?" in value)
        result = await client.get(detail)
        back = next(
            html.unescape(value)
            for value in re.findall(r'href="([^"]+)"', result.text)
            if "/problems/c/event?" in html.unescape(value)
        )
        state = parse_qs(urlsplit(back).query)
        assert state == {
            "search": ["Graph"],
            "category_slugs": ["graphs", "unknown"],
            "language": ["pt"],
            "judge_type": ["interactive"],
            "sort_by": ["title_asc"],
            "page": ["2"],
        }
        assert 'href="http://testserver/problems/c/event"' in page.text
        clear = await client.get("/problems/c/event")
        assert "Graph standard" in clear.text or "28 problems" in clear.text
        for value in ("", "unknown", "Interactive"):
            unfiltered = await client.get("/problems/c/event", params={"judge_type": value, "search": "standard"})
            assert "Graph standard" in unfiltered.text
