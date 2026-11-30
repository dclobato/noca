#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Source filter of ``GET /admin/problems`` and its option list."""

from __future__ import annotations

import html
import re
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.models.arena_problems import ArenaCollection, ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from shared.enumerations import ArenaRole, ProblemValidatorType, StatementLanguage
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token


async def _editor(session: AsyncSession, *, role: ArenaRole = ArenaRole.ARENA_JUDGE) -> ArenaUser:
    return await create_user(
        session, email=f"source-admin-{uuid.uuid4().hex[:8]}@test.example", role=role, can_edit=True
    )


async def _problem(
    session: AsyncSession, owner: ArenaUser, title: str, source: str | None, *, enabled: bool = False
) -> ArenaProblem:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner.id,
        title=title,
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.STANDARD,
    )
    problem.source = source  # raw, so a legacy blank value can be stored
    problem.enabled = enabled
    await session.commit()
    return problem


def _client(session: AsyncSession, user: ArenaUser) -> AsyncClient:
    app = build_admin_app(session)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, user)},
        follow_redirects=False,
    )


def _options(body: str) -> list[tuple[str, str, bool]]:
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


@pytest.mark.asyncio
async def test_admin_list_filters_by_exact_source_and_no_source(session: AsyncSession) -> None:
    """Exact source and "No source" (NULL and blank) both filter; status still ANDs."""
    admin = await _editor(session, role=ArenaRole.ARENA_ADMIN)
    await _problem(session, admin, "Admin ICPC Live", "ICPC", enabled=True)
    await _problem(session, admin, "Admin ICPC Draft", "ICPC")
    await _problem(session, admin, "Admin ICPC Regional", "ICPC Regional")
    await _problem(session, admin, "Admin Null Origin", None)
    await _problem(session, admin, "Admin Blank Origin", "")

    async with _client(session, admin) as client:
        exact = await client.get("/admin/problems", params={"source": "ICPC"})
        exact_live = await client.get("/admin/problems", params={"source": "ICPC", "status": "enabled"})
        searched = await client.get("/admin/problems", params={"source": "ICPC", "search": "Draft"})
        no_source = await client.get("/admin/problems", params={"source": "__none__"})

    assert exact.status_code == 200
    assert "Admin ICPC Live" in exact.text
    assert "Admin ICPC Draft" in exact.text
    assert "Admin ICPC Regional" not in exact.text
    assert ("ICPC", "ICPC (2)", True) in _options(exact.text)
    assert re.search(r'class="collapse arena-filter-more show"\s+id="problem-filter-more"', exact.text)
    assert "Admin ICPC Live" in exact_live.text
    assert "Admin ICPC Draft" not in exact_live.text
    assert "Admin ICPC Draft" in searched.text
    assert "Admin ICPC Live" not in searched.text
    assert "Admin Null Origin" in no_source.text
    assert "Admin Blank Origin" in no_source.text
    assert "Admin ICPC Live" not in no_source.text
    assert ("__none__", "No source (2)", True) in _options(no_source.text)


@pytest.mark.asyncio
async def test_editor_options_show_only_their_own_sources(session: AsyncSession) -> None:
    """A non-admin editor's select lists only sources of problems they own."""
    mine = await _editor(session)
    theirs = await _editor(session)
    await _problem(session, mine, "Mine", "Mine Contest")
    await _problem(session, theirs, "Theirs", "Their Contest")

    async with _client(session, mine) as client:
        response = await client.get("/admin/problems")

    assert response.status_code == 200
    assert [label for _value, label, _selected in _options(response.text)] == ["All sources", "Mine Contest (1)"]
    assert "Their Contest" not in response.text


@pytest.mark.asyncio
async def test_admin_options_ignore_the_other_active_filters(session: AsyncSession) -> None:
    """Status, owner, collection and language narrow the rows, never the select."""
    admin = await _editor(session, role=ArenaRole.ARENA_ADMIN)
    other = await _editor(session)
    collection = ArenaCollection(name="Source Admin Event", slug="source-admin-event")
    session.add(collection)
    await session.commit()
    live = await _problem(session, admin, "Live One", "Alpha", enabled=True)
    live.collection_id = collection.id
    live.statement_language = StatementLanguage.PT
    await _problem(session, other, "Draft One", "Beta")
    await _problem(session, admin, "Draft Two", None)
    await session.commit()

    async with _client(session, admin) as client:
        unfiltered = await client.get("/admin/problems")
        filtered = await client.get(
            "/admin/problems",
            params={
                "status": "enabled",
                "owner_id": admin.id,
                "collection": collection.slug,
                "language": "pt",
            },
        )

    expected = [("", "All sources", True), ("__none__", "No source (1)", False)]
    expected += [("Alpha", "Alpha (1)", False), ("Beta", "Beta (1)", False)]
    assert _options(unfiltered.text) == expected
    assert _options(filtered.text) == expected
    assert "Live One" in filtered.text
    assert "Draft One" not in filtered.text
