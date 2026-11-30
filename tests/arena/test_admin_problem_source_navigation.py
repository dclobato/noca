#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Every admin round trip that keeps the problem list's state keeps ``source`` too.

One test per path: chooser, new form, edit form, create (success and rejected),
update (keep editing, save and return, rejected), toggle-enabled and delete. The
editor's own ``source`` field is the problem's origin; the list filter rides as
``return_source`` so the two never collide.
"""

from __future__ import annotations

import html
import re
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_service
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token

_PASSWORD = "Senha@Forte1!"
_FILTER = "Maratona SBC"


async def _editor(session: AsyncSession) -> ArenaUser:
    user = await create_user(
        session, email=f"source-nav-{uuid.uuid4().hex[:8]}@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    user.password = _PASSWORD
    await session.commit()
    return user


async def _problem(session: AsyncSession, owner: ArenaUser, *, enabled: bool = False) -> ArenaProblem:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner.id,
        title="Navigable",
        source="Origin Of The Problem",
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


def _hidden_return_source(body: str) -> str | None:
    match = re.search(r'name="return_source"\s+value="([^"]*)"', body)
    return html.unescape(match.group(1)) if match else None


def _source_of(url: str) -> list[str] | None:
    return parse_qs(urlsplit(url).query).get("source")


def _list_links_keep_filter(body: str) -> bool:
    hrefs = [html.unescape(href) for href in re.findall(r'href="([^"]+)"', body)]
    return any(urlsplit(h).path == "/admin/problems" and _source_of(h) == [_FILTER] for h in hrefs)


def _form_payload(**overrides: str) -> dict[str, str]:
    data = {
        "title": "Source Save",
        "author_is_owner": "true",
        "source": "Origin Of The Problem",
        "time_limit_ms": "1000",
        "memory_limit_kb": "262144",
        "pids_limit": "64",
        "output_limit_in_bytes": "65536",
        "problem_statement": "updated stmt",
        "save_action": "disable",
        "return_source": _FILTER,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_chooser_carries_the_source(session: AsyncSession) -> None:
    """Both strategy links and the back link of the chooser keep the filter."""
    judge = await _editor(session)
    async with _client(session, judge) as client:
        chooser = await client.get("/admin/problems/new", params={"source": _FILTER})

    assert chooser.status_code == 200
    hrefs = [html.unescape(h) for h in re.findall(r'href="([^"]+)"', chooser.text)]
    strategy_links = [h for h in hrefs if "/admin/problems/new/" in h]
    assert strategy_links and all(_source_of(h) == [_FILTER] for h in strategy_links)
    assert _list_links_keep_filter(chooser.text)


@pytest.mark.asyncio
async def test_new_form_carries_the_source(session: AsyncSession) -> None:
    """The creation form posts the filter back and its Cancel keeps it."""
    judge = await _editor(session)
    async with _client(session, judge) as client:
        new_form = await client.get("/admin/problems/new/standard", params={"source": _FILTER})

    assert new_form.status_code == 200
    assert _hidden_return_source(new_form.text) == _FILTER
    assert _list_links_keep_filter(new_form.text)


@pytest.mark.asyncio
async def test_edit_form_carries_the_source(session: AsyncSession) -> None:
    """The edit form posts the filter back and its Cancel keeps it."""
    judge = await _editor(session)
    problem = await _problem(session, judge)
    async with _client(session, judge) as client:
        edit = await client.get(f"/admin/problems/{problem.id}/edit", params={"source": _FILTER})

    assert edit.status_code == 200
    assert _hidden_return_source(edit.text) == _FILTER
    assert _list_links_keep_filter(edit.text)


@pytest.mark.asyncio
async def test_create_success_keeps_the_source(session: AsyncSession) -> None:
    """A created problem lands on its judgment page with the list state, filter included."""
    judge = await _editor(session)
    async with _client(session, judge) as client:
        response = await client.post("/admin/problems/new/standard", data=_form_payload())

    assert response.status_code == 303
    assert _source_of(response.headers["location"]) == [_FILTER]


@pytest.mark.asyncio
async def test_rejected_create_keeps_the_source(session: AsyncSession) -> None:
    """A rejected create re-renders with the hidden filter and a Cancel that keeps it."""
    judge = await _editor(session)
    async with _client(session, judge) as client:
        response = await client.post("/admin/problems/new/standard", data=_form_payload(time_limit_ms="abc"))

    assert response.status_code == 422
    assert _hidden_return_source(response.text) == _FILTER
    assert _list_links_keep_filter(response.text)


@pytest.mark.asyncio
async def test_update_keep_editing_keeps_the_source(session: AsyncSession) -> None:
    """Keep editing returns to the editor with the list filter still attached."""
    judge = await _editor(session)
    problem = await _problem(session, judge)
    async with _client(session, judge) as client:
        response = await client.post(
            f"/admin/problems/{problem.id}/edit", data=_form_payload(save_action="keep_editing")
        )

    assert response.status_code == 303
    location = response.headers["location"]
    assert urlsplit(location).path == f"/admin/problems/{problem.id}/edit"
    assert _source_of(location) == [_FILTER]


@pytest.mark.asyncio
async def test_update_save_and_return_keeps_the_source(session: AsyncSession) -> None:
    """Saving and returning lands on the filtered list, not the problem's own origin."""
    judge = await _editor(session)
    problem = await _problem(session, judge)
    async with _client(session, judge) as client:
        response = await client.post(f"/admin/problems/{problem.id}/edit", data=_form_payload())

    assert response.status_code == 303
    assert response.headers["location"] == f"http://testserver/admin/problems?source=Maratona+SBC#{problem.id}"


@pytest.mark.asyncio
async def test_rejected_update_keeps_the_source(session: AsyncSession) -> None:
    """A rejected update re-renders with the hidden filter intact."""
    judge = await _editor(session)
    problem = await _problem(session, judge)
    async with _client(session, judge) as client:
        response = await client.post(f"/admin/problems/{problem.id}/edit", data=_form_payload(time_limit_ms="abc"))

    assert response.status_code == 422
    assert _hidden_return_source(response.text) == _FILTER
    assert _list_links_keep_filter(response.text)


@pytest.mark.asyncio
async def test_toggle_enabled_keeps_the_source(session: AsyncSession) -> None:
    """Disabling from the list redirects back to the filtered list."""
    judge = await _editor(session)
    problem = await _problem(session, judge, enabled=True)
    async with _client(session, judge) as client:
        response = await client.post(f"/admin/problems/{problem.id}/toggle-enabled", params={"source": _FILTER})

    assert response.status_code == 303
    assert response.headers["location"] == f"http://testserver/admin/problems?source=Maratona+SBC#{problem.id}"


@pytest.mark.asyncio
async def test_delete_keeps_the_source(session: AsyncSession) -> None:
    """The delete handler threads a posted filter into its redirect, like every other filter."""
    judge = await _editor(session)
    problem = await _problem(session, judge)
    async with _client(session, judge) as client:
        response = await client.post(
            f"/admin/problems/{problem.id}/delete", data={"password": _PASSWORD, "source": _FILTER}
        )

    assert response.status_code == 303
    assert response.headers["location"] == "http://testserver/admin/problems?source=Maratona+SBC"
