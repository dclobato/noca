#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The judge-type filter of ``GET /admin/problems`` and every flow that keeps list state.

Each admin round trip that already carries the list's filters (chooser, new and
edit forms, both saves, toggle-enabled, delete-unused-draft) must carry
``judge_type`` too, or returning to the list silently widens it.
"""

from __future__ import annotations

import html
import re
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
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
_INTERACTIVE = ProblemValidatorType.INTERACTIVE
_STANDARD = ProblemValidatorType.STANDARD


async def _editor(session: AsyncSession, *, role: ArenaRole = ArenaRole.ARENA_JUDGE) -> ArenaUser:
    user = await create_user(
        session, email=f"judge-type-admin-{uuid.uuid4().hex[:8]}@test.example", role=role, can_edit=True
    )
    user.password = _PASSWORD
    await session.commit()
    return user


async def _problem(
    session: AsyncSession,
    owner: ArenaUser,
    title: str,
    strategy: ProblemValidatorType,
    *,
    enabled: bool = False,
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
        validator_type=strategy,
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


def _hidden_judge_type(body: str) -> str | None:
    match = re.search(r'name="return_judge_type"\s+value="([^"]*)"', body)
    return match.group(1) if match else None


def _hrefs(body: str) -> list[str]:
    return [html.unescape(href) for href in re.findall(r'href="([^"]+)"', body)]


def _form_payload(**overrides: str) -> dict[str, str]:
    data = {
        "title": "Judge Type Save",
        "author_is_owner": "true",
        "time_limit_ms": "1000",
        "memory_limit_kb": "262144",
        "pids_limit": "64",
        "output_limit_in_bytes": "65536",
        "problem_statement": "updated stmt",
        "save_action": "disable",
        "return_judge_type": "interactive",
        "return_search": "graphs",
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_admin_list_filters_by_judge_type_and_status(session: AsyncSession) -> None:
    """The judge type ANDs with status; an unknown value means all judge types."""
    judge = await _editor(session)
    await _problem(session, judge, "Admin Standard Live", _STANDARD, enabled=True)
    await _problem(session, judge, "Admin Interactive Live", _INTERACTIVE, enabled=True)
    await _problem(session, judge, "Admin Interactive Draft", _INTERACTIVE)

    async with _client(session, judge) as client:
        by_type = await client.get("/admin/problems", params={"judge_type": "interactive"})
        by_type_and_status = await client.get(
            "/admin/problems", params={"judge_type": "interactive", "status": "disabled"}
        )
        unknown = await client.get("/admin/problems", params={"judge_type": "Interactive"})

    assert by_type.status_code == 200
    assert "Admin Interactive Live" in by_type.text
    assert "Admin Interactive Draft" in by_type.text
    assert "Admin Standard Live" not in by_type.text
    assert re.search(r'<option value="interactive"\s+selected', by_type.text)
    assert "Admin Interactive Draft" in by_type_and_status.text
    assert "Admin Interactive Live" not in by_type_and_status.text
    assert unknown.status_code == 200
    for title in ("Admin Standard Live", "Admin Interactive Live", "Admin Interactive Draft"):
        assert title in unknown.text


@pytest.mark.asyncio
async def test_admin_list_keeps_owner_scoping_under_the_filter(session: AsyncSession) -> None:
    """A non-admin editor never sees another owner's matching problem; an admin does."""
    mine = await _editor(session)
    theirs = await _editor(session)
    admin = await _editor(session, role=ArenaRole.ARENA_ADMIN)
    await _problem(session, mine, "Scoped Mine Interactive", _INTERACTIVE)
    await _problem(session, theirs, "Scoped Theirs Interactive", _INTERACTIVE)

    async with _client(session, mine) as client:
        editor_view = await client.get("/admin/problems", params={"judge_type": "interactive"})
    async with _client(session, admin) as client:
        admin_view = await client.get("/admin/problems", params={"judge_type": "interactive"})

    assert "Scoped Mine Interactive" in editor_view.text
    assert "Scoped Theirs Interactive" not in editor_view.text
    assert "Scoped Mine Interactive" in admin_view.text
    assert "Scoped Theirs Interactive" in admin_view.text


@pytest.mark.asyncio
async def test_chooser_and_new_form_carry_the_judge_type(session: AsyncSession) -> None:
    """The chooser hands the filter to both strategy forms, which post it back."""
    judge = await _editor(session)

    async with _client(session, judge) as client:
        chooser = await client.get("/admin/problems/new", params={"judge_type": "interactive"})
        new_form = await client.get("/admin/problems/new/standard", params={"judge_type": "interactive"})

    assert chooser.status_code == 200
    strategy_links = [href for href in _hrefs(chooser.text) if "/admin/problems/new/" in href]
    assert strategy_links
    assert all("judge_type=interactive" in href for href in strategy_links)
    assert any("/admin/problems?" in href and "judge_type=interactive" in href for href in _hrefs(chooser.text))
    assert new_form.status_code == 200
    assert _hidden_judge_type(new_form.text) == "interactive"


@pytest.mark.asyncio
async def test_rejected_create_keeps_the_judge_type(session: AsyncSession) -> None:
    """A create the form rejects re-renders with the posted return state intact."""
    judge = await _editor(session)

    async with _client(session, judge) as client:
        response = await client.post("/admin/problems/new/standard", data=_form_payload(time_limit_ms="abc"))

    assert response.status_code == 422
    assert _hidden_judge_type(response.text) == "interactive"
    assert any("/admin/problems?" in href and "judge_type=interactive" in href for href in _hrefs(response.text))


@pytest.mark.asyncio
async def test_edit_form_and_both_save_outcomes_keep_the_judge_type(session: AsyncSession) -> None:
    """Edit renders the filter, and saving returns to a list or editor that still has it."""
    judge = await _editor(session)
    problem = await _problem(session, judge, "Editable Standard", _STANDARD)

    async with _client(session, judge) as client:
        edit = await client.get(f"/admin/problems/{problem.id}/edit", params={"judge_type": "standard"})
        saved = await client.post(
            f"/admin/problems/{problem.id}/edit", data=_form_payload(return_judge_type="standard")
        )
        kept = await client.post(
            f"/admin/problems/{problem.id}/edit",
            data=_form_payload(return_judge_type="standard", save_action="keep_editing"),
        )

    assert edit.status_code == 200
    assert _hidden_judge_type(edit.text) == "standard"
    assert any("/admin/problems?" in href and "judge_type=standard" in href for href in _hrefs(edit.text))
    assert saved.status_code == 303
    assert saved.headers["location"] == (
        f"http://testserver/admin/problems?search=graphs&judge_type=standard#{problem.id}"
    )
    assert kept.status_code == 303
    assert kept.headers["location"].startswith(f"http://testserver/admin/problems/{problem.id}/edit?")
    assert "judge_type=standard" in kept.headers["location"]


@pytest.mark.asyncio
async def test_toggle_enabled_returns_to_the_filtered_list(session: AsyncSession) -> None:
    """Disabling from the list redirects back with the judge type kept."""
    judge = await _editor(session)
    problem = await _problem(session, judge, "Toggle Interactive", _INTERACTIVE, enabled=True)

    async with _client(session, judge) as client:
        response = await client.post(
            f"/admin/problems/{problem.id}/toggle-enabled", params={"judge_type": "interactive", "page": "2"}
        )

    assert response.status_code == 303
    assert (
        response.headers["location"] == f"http://testserver/admin/problems?page=2&judge_type=interactive#{problem.id}"
    )


@pytest.mark.asyncio
async def test_delete_unused_draft_returns_to_the_filtered_list(session: AsyncSession) -> None:
    """The delete handler threads a posted judge type into its redirect.

    The danger-zone modal posts no list state for any filter today; this pins the
    handler's contract, which matches every other filter it accepts.
    """
    judge = await _editor(session)
    problem = await _problem(session, judge, "Deletable Draft", _INTERACTIVE)

    async with _client(session, judge) as client:
        response = await client.post(
            f"/admin/problems/{problem.id}/delete",
            data={"password": _PASSWORD, "judge_type": "interactive", "search": "drafts"},
        )

    assert response.status_code == 303
    assert response.headers["location"] == "http://testserver/admin/problems?search=drafts&judge_type=interactive"
    problem_id = problem.id
    session.expunge_all()
    assert await session.scalar(select(ArenaProblem.id).where(ArenaProblem.id == problem_id)) is None
