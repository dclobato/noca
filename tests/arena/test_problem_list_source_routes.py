#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the Source filter of ``/problems`` and ``/problems/c/{slug}`` and its back-state."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCategory, ArenaCollection, ArenaProblem
from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import arena_problem_category_map
from shared.enumerations import ArenaRole, ProblemValidatorType, StatementLanguage
from tests.arena.test_arena_problem_detail_routes import (
    _build_problem_detail_app,
    _create_enabled_problem,
    _create_problem_set,
    _create_user,
    _login_token,
)


async def _author(session: AsyncSession, tag: str) -> ArenaUser:
    return await _create_user(
        session, name=f"Src {tag}", email=f"src-route-{tag}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )


async def _sourced(
    session: AsyncSession,
    author: ArenaUser,
    title: str,
    source: str | None,
    *,
    enabled: bool = True,
    collection_id: str | None = None,
    validator_type: ProblemValidatorType = ProblemValidatorType.STANDARD,
) -> ArenaProblem:
    problem = await _create_enabled_problem(session, author, title=title, validator_type=validator_type)
    problem.source = source
    problem.enabled = enabled
    problem.collection_id = collection_id
    await session.commit()
    return problem


def _hrefs(body: str) -> list[str]:
    return [html.unescape(href) for href in re.findall(r'href="([^"]+)"', body)]


def _options(body: str) -> list[tuple[str, str, bool]]:
    """Return the Source select's options as ``(value, label, selected)``."""
    select = re.search(
        r'<select class="form-select form-select-sm" id="source" name="source">(.*?)</select>', body, re.S
    )
    assert select is not None
    return [
        (html.unescape(value), html.unescape(label.strip()), bool(selected))
        for value, selected, label in re.findall(
            r'<option value="([^"]*)"\s*(selected)?\s*>([^<]*)</option>', select.group(1)
        )
    ]


def _client(app: object, user: ArenaUser | None = None) -> AsyncClient:
    cookies = {"arena_access_token": _login_token(app, user)} if user else None  # type: ignore[arg-type]
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_list_filters_exactly_and_offers_only_enabled_sources(session: AsyncSession) -> None:
    """Rows, total, options and detail links all follow the exact source."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "list")
    await _sourced(session, author, "Exact Match", "OBI")
    await _sourced(session, author, "Partial Match", "OBI 2025")
    await _sourced(session, author, "No Origin", None)
    await _sourced(session, author, "Disabled One", "Secret Contest", enabled=False)

    async with _client(app) as client:
        filtered = await client.get("/problems", params={"source": "OBI"})
        plain = await client.get("/problems")

    assert filtered.status_code == 200
    assert "Exact Match" in filtered.text
    assert "Partial Match" not in filtered.text
    assert "1 problem<" in filtered.text or "1 problem\n" in filtered.text
    assert "back_source=OBI" in filtered.text
    assert "back_source" not in plain.text
    assert re.search(r'class="collapse arena-filter-more show"\s+id="problem-filter-more"', filtered.text)
    assert _options(plain.text) == [
        ("", "All sources", True),
        ("__none__", "No source (1)", False),
        ("OBI", "OBI (1)", False),
        ("OBI 2025", "OBI 2025 (1)", False),
    ]
    assert "Secret Contest" not in plain.text
    assert ("OBI", "OBI (1)", True) in _options(filtered.text)


@pytest.mark.asyncio
async def test_source_ands_with_search_categories_language_judge_type_and_sort(session: AsyncSession) -> None:
    """Every other filter narrows the source selection rather than widening it."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "and")
    category = ArenaCategory(name="Src Graphs", slug="src-graphs")
    session.add(category)
    await session.commit()
    keep_a = await _sourced(session, author, "Kept Alpha Graph", "ICPC")
    keep_b = await _sourced(session, author, "Kept Beta Graph", "ICPC")
    wrong_language = await _sourced(session, author, "Kept Gamma Graph", "ICPC")
    other_source = await _sourced(session, author, "Other Delta Graph", "OBI")
    no_category = await _sourced(session, author, "Kept Epsilon Plain", "ICPC")
    for problem in (keep_a, keep_b, wrong_language, other_source, no_category):
        problem.statement_language = StatementLanguage.PT
    wrong_language.statement_language = StatementLanguage.EN
    interactive = await _sourced(
        session, author, "Kept Zeta Graph", "ICPC", validator_type=ProblemValidatorType.INTERACTIVE
    )
    interactive.statement_language = StatementLanguage.PT
    await session.commit()
    await session.execute(
        arena_problem_category_map.insert(),
        [
            {"problem_id": p.id, "category_id": category.id}
            for p in (keep_a, keep_b, wrong_language, other_source, interactive)
        ],
    )
    await session.commit()

    params = {
        "source": "ICPC",
        "category_slugs": "src-graphs",
        "language": "pt",
        "judge_type": "standard",
        "sort_by": "title_desc",
    }
    async with _client(app) as client:
        combined = await client.get("/problems", params=params)
        searched = await client.get("/problems", params={"source": "ICPC", "search": "Beta"})

    assert combined.status_code == 200
    titles = re.findall(r"Kept \w+ \w+|Other \w+ \w+", combined.text)
    assert [t for t in dict.fromkeys(titles)] == ["Kept Beta Graph", "Kept Alpha Graph"]
    assert "Kept Beta Graph" in searched.text
    assert "Kept Alpha Graph" not in searched.text


@pytest.mark.asyncio
async def test_collection_page_scopes_options_and_legacy_redirect_keeps_source(session: AsyncSession) -> None:
    """The collection combo is scoped; clear keeps the path; the legacy 302 keeps ``source``."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "collection")
    collection = ArenaCollection(name="Src Event", slug="src-event")
    session.add(collection)
    await session.commit()
    await _sourced(session, author, "Event Problem", "Event Final", collection_id=collection.id)
    await _sourced(session, author, "Elsewhere Problem", "Somewhere Else")

    async with _client(app) as client:
        page = await client.get("/problems/c/src-event", params={"source": "Event Final"})
        legacy = await client.get(
            "/problems", params={"collection": "src-event", "source": "Event Final"}, follow_redirects=False
        )

    assert page.status_code == 200
    assert "Event Problem" in page.text
    assert [label for _value, label, _selected in _options(page.text)] == ["All sources", "Event Final (1)"]
    assert any(
        urlsplit(href).path == "/problems/c/src-event" and not urlsplit(href).query for href in _hrefs(page.text)
    )
    assert legacy.status_code == 302
    location = urlsplit(legacy.headers["location"])
    assert location.path == "/problems/c/src-event"
    assert parse_qs(location.query)["source"] == ["Event Final"]


@pytest.mark.asyncio
async def test_unknown_source_is_echoed_and_lists_nothing(session: AsyncSession) -> None:
    """A stale link still filters, and the select shows what is active so it can be cleared."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "unknown")
    await _sourced(session, author, "Some Problem", "Known")

    async with _client(app) as client:
        response = await client.get("/problems", params={"source": "Gone <Contest>"})

    assert response.status_code == 200
    assert "Some Problem" not in response.text
    assert "0 problems" in response.text
    assert _options(response.text)[-1] == ("Gone <Contest>", "Gone <Contest>", True)
    assert "<Contest>" not in response.text


@pytest.mark.asyncio
async def test_arrows_stay_inside_the_source_and_back_restores_it(session: AsyncSession) -> None:
    """Previous/Next walk only the selected source; Back rebuilds ``?source=``."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "arrows")
    first = await _sourced(session, author, "Arrow One", "Walk")
    await _sourced(session, author, "Arrow Skip", "Other")
    second = await _sourced(session, author, "Arrow Two", "Walk")
    reader = await _create_user(session, name="Src Reader", email="src-reader@test.example", role=ArenaRole.ARENA_USER)

    async with _client(app, reader) as client:
        page = await client.get(f"/problems/{first.arena_number}", params={"back_source": "Walk"})

    hrefs = _hrefs(page.text)
    next_hrefs = [h for h in hrefs if re.search(rf"/problems/{second.arena_number}\?", h)]
    assert next_hrefs and parse_qs(urlsplit(next_hrefs[0]).query)["back_source"] == ["Walk"]
    assert not any(re.search(rf"/problems/{first.arena_number + 1}\?", h) for h in hrefs)
    back = [h for h in hrefs if urlsplit(h).path == "/problems" and urlsplit(h).query]
    assert any(parse_qs(urlsplit(h).query).get("source") == ["Walk"] for h in back)


@pytest.mark.asyncio
async def test_problem_set_add_keeps_the_source_back_state(session: AsyncSession) -> None:
    """The add-to-set form carries ``back_source`` and the redirect returns it."""
    app = _build_problem_detail_app(session)
    teacher = await _create_user(
        session, name="Src Teacher", email="src-teacher@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _sourced(session, teacher, "Assignable", "Walk")
    _arena_class, problem_set = await _create_problem_set(
        session, teacher=teacher, name="Src target", starts_on=datetime.now(UTC) + timedelta(days=5), deadline=None
    )

    async with _client(app, teacher) as client:
        detail = await client.get(f"/problems/{problem.arena_number}", params={"back_source": "Walk"})
        response = await client.post(
            f"/problems/{problem.arena_number}/problem-sets",
            data={"problem_set_id": problem_set.id, "back_source": " Walk "},
            follow_redirects=False,
        )

    assert re.search(r'name="back_source"\s+value="Walk"', detail.text)
    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/problems/{problem.arena_number}?back_source=Walk")
