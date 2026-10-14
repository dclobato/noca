#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Entry link and page shell of the similarity report interface (#307)."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from html import unescape
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.routes.problem_sets_similarity import router as similarity_router
from arena.services.arena_class_service import create_class
from shared.enumerations import ArenaRole
from tests.arena.test_arena_classes_routes import _build_app, _closed_set, _create_problem, _create_user, _token
from tests.arena.test_similarity_report import _get, _scene


async def _report_page(session: AsyncSession, *, closed: bool, query: str = "") -> str:
    """Render the teacher's problem-set report of a closed or open list."""
    judge = await _create_user(
        session, name="Judge", email=f"judge-{uuid4().hex}@test.example", role=ArenaRole.ARENA_JUDGE
    )
    arena_class = await create_class(
        session,
        actor_id=judge.id,
        actor_role=judge.role,
        name="Class",
        starts_on=date.today(),
        finishes_on=date.today() + timedelta(days=10),
    )
    problem = await _create_problem(session, judge, title="Sum", rating=50)
    problem_set = await _closed_set(session, judge, arena_class.id, name="Week", days_ago=2, problems=[problem])
    if not closed:
        problem_set.deadline = datetime.now(UTC) + timedelta(days=1)
    await session.commit()
    app = _build_app(session)
    app.include_router(similarity_router)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, judge)},
    ) as client:
        response = await client.get(f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/report{query}")
    assert response.status_code == 200
    return response.text


async def test_closed_list_report_offers_the_entry_with_navigation_context(session: AsyncSession) -> None:
    html = await _report_page(session, closed=True, query="?page=2&back_search=a%26b")
    match = re.search(r'href="([^"]+)"\s+class="btn btn-outline-secondary btn-sm"\s+data-similarity-entry', html)
    assert match, "entry link missing"
    href = match.group(1).replace("&amp;", "&")
    assert "/similarity" in href
    assert "page=2" in href
    assert "back_search=a%26b" in href


async def test_open_list_report_hides_the_entry(session: AsyncSession) -> None:
    html = await _report_page(session, closed=False)
    assert "data-similarity-entry" not in html


async def test_report_page_has_controls_hooks_and_no_inline_script_or_style(session: AsyncSession) -> None:
    scene = await _scene(session)
    response = await _get(session, scene.teacher, scene.base())
    html = response.text
    for hook in (
        "data-similarity-report",
        "data-similarity-controls",
        "data-similarity-threshold",
        "data-similarity-n-auto",
        "data-similarity-aggregate",
        "data-similarity-graph",
        "data-similarity-graph-detail",
        "data-similarity-problems",
        "data-nav-query",
    ):
        assert hook in html, hook
    assert 'type="application/json"' in html
    assert " style=" not in html
    page = html[html.index("data-similarity-report") :]
    inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", page)
    assert all('type="application/json"' in attrs for attrs in inline_scripts)
    assert "noca-similarity-matrix.js" in html
    assert "arena-similarity-report.js" in html
    assert "arena-similarity-graph.js" in html
    assert "echarts.min.js" in html
    assert "noca-echarts-theme.js" in html
    assert "Group 1:" in html or "No two students reach" in html


async def test_initial_payload_cannot_close_its_script_tag(session: AsyncSession) -> None:
    scene = await _scene(session)
    response = await _get(session, scene.teacher, scene.base())
    blob = re.search(r'<script id="similarity-initial"[^>]*>(.*?)</script>', response.text, re.S)
    assert blob is not None
    assert "</" not in blob.group(1)


async def test_group_pairs_are_folded_by_default(session: AsyncSession) -> None:
    scene = await _scene(session)
    response = await _get(session, scene.teacher, scene.base())
    for tag in re.findall(r"<details[^>]*data-similarity-pairs[^>]*>", response.text):
        assert " open" not in tag


async def test_avatar_revisions_reach_the_refreshing_script_as_valid_json(session: AsyncSession) -> None:
    scene = await _scene(session)
    response = await _get(session, scene.teacher, scene.base())
    match = re.search(r"data-avatar-revisions='([^']*)'", response.text)
    assert match is not None
    assert isinstance(json.loads(unescape(match.group(1))), dict)
    assert "?v=__avatar_revision__" in response.text
