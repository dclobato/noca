#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the judge-type filter of ``GET /problems`` and its back-state.

The filter chip itself is built in the browser by the generic ``filter-bar.js``,
which needs no change for a new select; these tests pin the server-rendered state
it reads instead: the selected option and the expanded "More filters" panel.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena.test_arena_problem_detail_routes import (
    _build_problem_detail_app,
    _create_enabled_problem,
    _create_problem_set,
    _create_user,
    _login_token,
)

_INTERACTIVE = ProblemValidatorType.INTERACTIVE
_STANDARD = ProblemValidatorType.STANDARD


async def _author(session: AsyncSession, tag: str) -> ArenaUser:
    return await _create_user(
        session,
        name=f"Judge Type {tag}",
        email=f"judge-type-{tag}@test.example",
        role=ArenaRole.ARENA_JUDGE,
        can_edit=True,
    )


async def _interleaved(session: AsyncSession, author: ArenaUser) -> list[ArenaProblem]:
    """Create standard and interactive problems alternating by arena number."""
    pattern = [_STANDARD, _INTERACTIVE, _STANDARD, _INTERACTIVE, _STANDARD, _INTERACTIVE, _STANDARD]
    return [
        await _create_enabled_problem(session, author, title=f"Mixed {index} {strategy.value}", validator_type=strategy)
        for index, strategy in enumerate(pattern)
    ]


def _hrefs(body: str) -> list[str]:
    return [html.unescape(href) for href in re.findall(r'href="([^"]+)"', body)]


def _next_href(body: str, current: int) -> str | None:
    """Return the detail page's "next problem" arrow href, if any."""
    for href in _hrefs(body):
        match = re.search(r"/problems/(\d+)(?:\?|$)", href)
        if match and int(match.group(1)) > current:
            return href
    return None


@pytest.mark.asyncio
async def test_list_filters_by_judge_type_and_garbage_means_all(session: AsyncSession) -> None:
    """A known type narrows rows and total; blank and unknown values list everything."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "list")
    await _create_enabled_problem(session, author, title="Plain Standard", validator_type=_STANDARD)
    await _create_enabled_problem(session, author, title="Chatty Interactive", validator_type=_INTERACTIVE)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        filtered = await client.get("/problems", params={"judge_type": "interactive"})
        unknown = await client.get("/problems", params={"judge_type": "klingon"})
        blank = await client.get("/problems", params={"judge_type": ""})

    assert filtered.status_code == 200
    assert "Chatty Interactive" in filtered.text
    assert "Plain Standard" not in filtered.text
    assert "1 problem<" in filtered.text or "1 problem\n" in filtered.text
    for response in (unknown, blank):
        assert response.status_code == 200
        assert "Chatty Interactive" in response.text
        assert "Plain Standard" in response.text
    # The select keeps the choice and the panel opens because a filter is active.
    assert re.search(r'<option value="interactive"\s+selected', filtered.text)
    assert "All judge types" in filtered.text
    assert "Output checker" in filtered.text
    assert 'id="problem-filter-more"' in filtered.text
    assert re.search(r'class="collapse arena-filter-more show"\s+id="problem-filter-more"', filtered.text)
    assert not re.search(r'class="collapse arena-filter-more show"\s+id="problem-filter-more"', unknown.text)
    # Detail links carry the filter so the detail page can come back to it.
    assert "back_judge_type=interactive" in filtered.text
    assert "back_judge_type" not in unknown.text


@pytest.mark.asyncio
async def test_checker_filter_renders_the_normal_empty_list(session: AsyncSession) -> None:
    """No stored checker problem means the ordinary empty state, never an error."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "empty")
    await _create_enabled_problem(session, author, title="Only Standard", validator_type=_STANDARD)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/problems", params={"judge_type": "checker"})

    assert response.status_code == 200
    assert "Only Standard" not in response.text
    assert "0 problems" in response.text


@pytest.mark.asyncio
async def test_arrows_stay_interactive_across_hops_and_back_restores_the_filter(session: AsyncSession) -> None:
    """List -> detail -> next -> next -> back never leaves the interactive set."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "hops")
    problems = await _interleaved(session, author)
    interactive_numbers = [p.arena_number for p in problems if p.validator_type is _INTERACTIVE]
    reader = await _create_user(
        session, name="Hop Reader", email="judge-type-reader@test.example", role=ArenaRole.ARENA_USER
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, reader)},
    ) as client:
        listing = await client.get("/problems", params={"judge_type": "interactive"})
        first_href = next(href for href in _hrefs(listing.text) if f"/problems/{interactive_numbers[0]}?" in href)
        visited = [interactive_numbers[0]]
        page = await client.get(first_href)
        for _ in range(2):
            assert page.status_code == 200
            href = _next_href(page.text, visited[-1])
            assert href is not None
            assert "back_judge_type=interactive" in href
            number = int(re.search(r"/problems/(\d+)\?", href).group(1))  # type: ignore[union-attr]
            visited.append(number)
            page = await client.get(href)
        assert page.status_code == 200

    assert visited == interactive_numbers
    # The last interactive problem has no next neighbour inside the filter.
    assert _next_href(page.text, visited[-1]) is None
    back_hrefs = [href for href in _hrefs(page.text) if "/problems?" in href]
    assert any("judge_type=interactive" in href for href in back_hrefs)


@pytest.mark.asyncio
async def test_detail_drops_an_unknown_back_judge_type(session: AsyncSession) -> None:
    """A garbage back-state value is neither applied to the arrows nor re-emitted."""
    app = _build_problem_detail_app(session)
    author = await _author(session, "garbage")
    problems = await _interleaved(session, author)
    reader = await _create_user(
        session, name="Garbage Reader", email="judge-type-garbage-reader@test.example", role=ArenaRole.ARENA_USER
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, reader)},
    ) as client:
        page = await client.get(f"/problems/{problems[1].arena_number}", params={"back_judge_type": "klingon"})

    assert page.status_code == 200
    assert "klingon" not in page.text
    # Unfiltered, the next neighbour is the adjacent standard problem.
    assert _next_href(page.text, problems[1].arena_number) is not None
    assert f"/problems/{problems[2].arena_number}" in (_next_href(page.text, problems[1].arena_number) or "")


@pytest.mark.asyncio
async def test_problem_set_add_keeps_the_judge_type_back_state(session: AsyncSession) -> None:
    """Adding the problem to a set returns to a detail page that still carries the filter."""
    app = _build_problem_detail_app(session)
    teacher = await _create_user(
        session, name="Judge Type Teacher", email="judge-type-teacher@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _create_enabled_problem(session, teacher, validator_type=_INTERACTIVE)
    _arena_class, problem_set = await _create_problem_set(
        session,
        teacher=teacher,
        name="Judge type target",
        starts_on=datetime.now(UTC) + timedelta(days=5),
        deadline=None,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, teacher)},
    ) as client:
        detail = await client.get(f"/problems/{problem.arena_number}", params={"back_judge_type": "interactive"})
        response = await client.post(
            f"/problems/{problem.arena_number}/problem-sets",
            data={"problem_set_id": problem_set.id, "back_judge_type": "interactive"},
            follow_redirects=False,
        )

    assert re.search(r'name="back_judge_type"\s+value="interactive"', detail.text)
    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/problems/{problem.arena_number}?back_judge_type=interactive")
