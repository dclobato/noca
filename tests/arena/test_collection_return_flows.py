#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Metadata field feedback, assignment return-state, and safe contextual targets."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaCollection
from arena.routes.admin_problem_form_views import safe_next_path
from arena.services.session_service import safe_next_url
from shared.enumerations import ArenaRole
from tests.arena.collection_test_helpers import collection_app
from tests.arena.test_arena_problem_detail_routes import (
    _create_enabled_problem,
    _create_problem_set,
    _create_user,
    _login_token,
)


@pytest.mark.parametrize("selection", ["valid", "invalid", "stale", "missing"])
@pytest.mark.parametrize("sort", [None, "title_desc"])
@pytest.mark.parametrize("path_scope", [False, True])
async def test_add_to_set_returns_context_on_success_and_error(
    session: AsyncSession, selection: str, sort: str | None, path_scope: bool
) -> None:
    """303 keeps an existing origin collection; abandoning an unknown scope resets its page."""
    app = collection_app(session)
    teacher = await _create_user(
        session, name="Teacher", email="collection-return@example.org", role=ArenaRole.ARENA_JUDGE
    )
    collection = ArenaCollection(name="Event", slug="event")
    session.add(collection)
    await session.commit()
    problem = await _create_enabled_problem(session, teacher)
    problem.collection_id = collection.id
    await session.commit()
    _, target_set = await _create_problem_set(
        session,
        teacher=teacher,
        name="Collection assignment",
        starts_on=datetime.now(UTC) + timedelta(days=3),
        deadline=None,
    )
    if selection == "stale":
        problem.collection_id = None
        await session.commit()
    form = {
        "problem_set_id": target_set.id if selection == "valid" else "missing",
        "back_collection_path": str(path_scope).lower(),
        "back_collection_slug": "missing" if selection == "missing" else "event",
        "back_page": "2",
        "back_search": "Graph",
        "back_category_slugs": ["trees", "graphs"],
        "back_language": "pt",
        "back_judge_type": "interactive",
        **({"back_sort_by": sort} if sort else {}),
    }
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, teacher)},
    ) as client:
        response = await client.post(f"/problems/{problem.arena_number}/problem-sets", data=form)
    assert response.status_code == 303
    parts = urlsplit(response.headers["location"])
    if selection in {"stale", "missing"} or not path_scope:
        assert parts.path == f"/problems/{problem.arena_number}"
        assert parse_qs(parts.query)["back_search"] == ["Graph"]
        assert parse_qs(parts.query)["back_sort_by"] == [sort or "relevance"]
        state = parse_qs(parts.query)
        assert state.get("back_collection_slug") == (None if selection == "missing" else ["event"])
        assert state.get("back_page", ["1"]) == (["1"] if selection == "missing" else ["2"])
    else:
        assert parts.path == f"/problems/c/event/{problem.arena_number}"
        assert parse_qs(parts.query) == {
            "back_page": ["2"],
            "back_search": ["Graph"],
            "back_category_slugs": ["trees", "graphs"],
            "back_language": ["pt"],
            "back_judge_type": ["interactive"],
            "back_sort_by": [sort or "relevance"],
        }


async def test_bad_metadata_keeps_text_and_logo_and_scoped_csp(session: AsyncSession) -> None:
    """Rejected metadata renders field feedback without changing saved data."""
    app = collection_app(session)
    admin = await _create_user(session, name="Admin", email="collection-form@example.org", role=ArenaRole.ARENA_ADMIN)
    collection = ArenaCollection(
        name="Event", slug="event", description="Saved", logo_base64="aGVsbG8=", logo_mime="image/png"
    )
    session.add(collection)
    await session.commit()
    path = f"/admin/collections/{collection.id}/edit"
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        response = await client.post(
            path,
            data={
                "name": "Typed name",
                "slug": "typed-slug",
                "url": "ftp://example.org",
                "description": "Unsaved text",
            },
        )
        global_page = await client.get("/problems")
        scoped_page = await client.get("/problems/c/event")
    assert response.status_code == 422
    assert all(
        text in response.text
        for text in ["Typed name", "typed-slug", "Unsaved text", 'id="collection-url-error"', "ftp://example.org"]
    )
    assert "http: https:" in response.headers["content-security-policy"]
    assert "http: https:" in scoped_page.headers["content-security-policy"]
    assert "img-src 'self' data: blob: http: https:" not in global_page.headers["content-security-policy"]
    await session.refresh(collection)
    assert (collection.name, collection.description, collection.has_logo) == ("Event", "Saved", True)


def test_login_and_editor_next_accept_contextual_path() -> None:
    """Existing same-origin validators preserve contextual routes and their query."""
    target = "/problems/c/event/123?back_judge_type=interactive"
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    assert safe_next_path(target) == target
    assert safe_next_url(target, request) == target
