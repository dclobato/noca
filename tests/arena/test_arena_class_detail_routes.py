#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the tabbed student-facing Arena class page."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.routes.student_problem_sets import router as arena_student_problem_sets_router
from arena.services import (
    arena_class_membership_service,
    arena_problem_set_service,
    arena_student_problem_set_service,
)
from arena.services.arena_problem_set_service import ArenaProblemSetPermissionError
from shared.enumerations import ArenaRole
from tests.arena.test_arena_class_manage_routes import _class, _client, _hrefs, _judge, _problem_set
from tests.arena.test_arena_classes_routes import TODAY, _create_user, _enroll
from tests.arena.test_arena_classes_routes import _build_app as _build_classes_app

BOARD_NOTE = "Register for this class to see its notice board."
SETS_NOTE = "Register for this class to see its problem sets."


def _build_app(session: AsyncSession) -> FastAPI:
    """Build the class test app plus the real student problem-set detail route."""
    app = _build_classes_app(session)
    app.include_router(arena_student_problem_sets_router)
    return app


async def _user(session: AsyncSession, tag: str, role: ArenaRole = ArenaRole.ARENA_USER) -> ArenaUser:
    """Create a user with a unique email."""
    return await _create_user(session, name=f"User {tag}", email=f"{tag}@detail.example", role=role)


async def _member(session: AsyncSession, class_id: str, tag: str, role: ArenaRole = ArenaRole.ARENA_USER) -> ArenaUser:
    """Create a user actively enrolled in a class."""
    user = await _user(session, tag, role)
    await _enroll(session, class_id, user.id)
    await session.commit()
    return user


def _forbid_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any call to the student problem-set listing fail the test."""

    async def _must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the problem-set list was queried")

    monkeypatch.setattr(arena_student_problem_set_service, "list_student_problem_sets_paginated", _must_not_run)


# --------------------------------------------------------------------------
# Tab selection (RF-02) and the block above the tabs (RF-01)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", "board"),
        ("?tab=board", "board"),
        ("?tab=nope", "board"),
        ("?tab=details", "board"),
        ("?tab=problem-sets", "problem-sets"),
    ],
)
async def test_tab_parameter_selects_the_rendered_tab(session: AsyncSession, query: str, expected: str) -> None:
    judge = await _judge(session, "tabs-detail")
    arena_class = await _class(session, judge)
    student = await _member(session, arena_class.id, "student-tabs")

    app = _build_app(session)
    async with _client(app, student) as client:
        response = await client.get(f"/classes/{arena_class.id}{query}", follow_redirects=False)

    assert response.status_code == 200
    assert f'data-class-detail-tab="{expected}"' in response.text
    assert response.text.count('aria-current="page"') == 1
    markers = {"board": "No notices yet", "problem-sets": "No problem sets yet"}
    for tab, marker in markers.items():
        assert (marker in response.text) == (tab == expected), tab
    # The requested value is never echoed: only a normalized tab reaches the page.
    assert "nope" not in response.text
    # Two tabs, in order; the default one carries no parameter.
    base = f"http://testserver/classes/{arena_class.id}"
    assert _hrefs(response, rf"/classes/{arena_class.id}(\?tab=|$)") == [base, f"{base}?tab=problem-sets"]
    active = base if expected == "board" else f"{base}?tab=problem-sets"
    link = response.text.split('aria-current="page"')[0].rsplit("<a ", 1)[1]
    assert f'href="{active}"' in link
    assert "nav-link active" in link


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_USER])
async def test_class_data_stays_above_both_tabs_without_manage_link(session: AsyncSession, role: ArenaRole) -> None:
    judge = await _judge(session, f"top-{role.value}")
    arena_class = await _class(session, judge, name="Graphs 101", description="All about graphs")
    if role == ArenaRole.ARENA_JUDGE:
        viewer = judge
    elif role == ArenaRole.ARENA_ADMIN:
        viewer = await _user(session, "top-admin", ArenaRole.ARENA_ADMIN)
    else:
        viewer = await _member(session, arena_class.id, "top-student")

    app = _build_app(session)
    for query in ("", "?tab=problem-sets"):
        async with _client(app, viewer) as client:
            response = await client.get(f"/classes/{arena_class.id}{query}")
        assert response.status_code == 200
        for expected in (
            "Graphs 101",
            "All about graphs",
            TODAY.isoformat(),
            (TODAY + timedelta(days=10)).isoformat(),
            judge.nome,
            "No affiliation",
            "Registered users",
            "Back to classes",
        ):
            assert expected in response.text, (query, expected)
        assert _hrefs(response, r"/classes/registered#") == [
            f"http://testserver/classes/registered#class-{arena_class.id}"
        ]
        assert _hrefs(response, rf"/classes/{arena_class.id}/manage") == []


# --------------------------------------------------------------------------
# Notice-board tab (RF-03)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_USER])
async def test_board_tab_is_an_empty_state_that_never_lists_problem_sets(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, role: ArenaRole
) -> None:
    judge = await _judge(session, f"board-{role.value}")
    arena_class = await _class(session, judge)
    await _problem_set(session, judge, arena_class.id, name="Hidden Week")
    if role == ArenaRole.ARENA_JUDGE:
        viewer = judge
    elif role == ArenaRole.ARENA_ADMIN:
        viewer = await _user(session, "board-admin", ArenaRole.ARENA_ADMIN)
    else:
        viewer = await _member(session, arena_class.id, "board-student")
    _forbid_listing(monkeypatch)

    app = _build_app(session)
    async with _client(app, viewer) as client:
        response = await client.get(f"/classes/{arena_class.id}")

    assert response.status_code == 200
    assert "No notices yet" in response.text
    assert "Notices published to this class will be listed here." in response.text
    assert "<table" not in response.text
    assert "Hidden Week" not in response.text
    assert "row-href.js" not in response.text
    assert "highlight-row.js" not in response.text


# --------------------------------------------------------------------------
# Problem-sets tab (RF-04)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_problem_sets_tab_lists_clickable_rows_with_membership_columns(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = await _judge(session, "sets")
    arena_class = await _class(session, judge)
    problem_set = await arena_problem_set_service.create_problem_set(
        session,
        actor_id=judge.id,
        actor_role=judge.role,
        class_id=arena_class.id,
        name="Week 1",
        description="Warm-up problems",
    )
    await session.commit()
    student = await _member(session, arena_class.id, "sets-student")
    enrolled_admin = await _member(session, arena_class.id, "sets-enrolled-admin", ArenaRole.ARENA_ADMIN)
    admin = await _user(session, "sets-admin", ArenaRole.ARENA_ADMIN)

    per_page: list[int] = []
    real_listing = arena_student_problem_set_service.list_student_problem_sets_paginated

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        per_page.append(kwargs["params"].per_page)
        return await real_listing(*args, **kwargs)

    monkeypatch.setattr(arena_student_problem_set_service, "list_student_problem_sets_paginated", _spy)

    app = _build_app(session)
    # The progress columns follow membership, not role.
    for viewer, has_progress in ((student, True), (enrolled_admin, True), (judge, False), (admin, False)):
        async with _client(app, viewer) as client:
            response = await client.get(f"/classes/{arena_class.id}?tab=problem-sets")
        assert response.status_code == 200, viewer.email_normalizado
        for header in ("Problems", "Start date", "Deadline", "Status"):
            assert f">{header}</th>" in response.text
        for header in ("AC'd", "No submission"):
            assert (f">{header}</th>" in response.text) == has_progress, (viewer.email_normalizado, header)
        assert "Week 1" in response.text
        assert "Warm-up problems" in response.text
        assert 'data-label="Problems">0</td>' in response.text
        assert f'id="set-{problem_set.id}"' in response.text
        assert "arena-clickable-row" in response.text
        assert _hrefs(response, r"/my-problem-sets/") == [
            f"http://testserver/classes/{arena_class.id}/my-problem-sets/{problem_set.id}"
        ]
        assert "row-href.js" in response.text
        assert "highlight-row.js" in response.text
        assert "No notices yet" not in response.text
    assert per_page == [200, 200, 200, 200]


@pytest.mark.asyncio
async def test_problem_sets_tab_keeps_its_empty_state(session: AsyncSession) -> None:
    judge = await _judge(session, "sets-empty")
    arena_class = await _class(session, judge)
    student = await _member(session, arena_class.id, "sets-empty-student")

    app = _build_app(session)
    async with _client(app, student) as client:
        response = await client.get(f"/classes/{arena_class.id}?tab=problem-sets")

    assert response.status_code == 200
    assert "No problem sets yet" in response.text
    assert "Problem sets for this class will appear here." in response.text
    assert "<table" not in response.text


# --------------------------------------------------------------------------
# Viewers without access to the class content (RF-05)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_prospective_student_sees_only_access_notes(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    judge = await _judge(session, f"open-{pending}")
    arena_class = await _class(session, judge, name="Open Class", allow_self_registration=True)
    await _problem_set(session, judge, arena_class.id, name="Secret Week")
    prospective = await _user(session, f"prospective-{pending}")
    if pending:
        # A pending request is not a membership: the content stays closed.
        await arena_class_membership_service.request_registration(
            session, user_id=prospective.id, class_id=arena_class.id
        )
        await session.commit()
    _forbid_listing(monkeypatch)

    app = _build_app(session)
    for query, note, other_note in (("", BOARD_NOTE, SETS_NOTE), ("?tab=problem-sets", SETS_NOTE, BOARD_NOTE)):
        async with _client(app, prospective) as client:
            response = await client.get(f"/classes/{arena_class.id}{query}")
        assert response.status_code == 200
        assert "Open Class" in response.text
        assert "Ask registration" in response.text
        assert response.text.count('aria-current="page"') == 1
        assert "Notice board" in response.text
        assert "Problem sets" in response.text
        assert note in response.text
        assert other_note not in response.text
        for content in ("Secret Week", "No notices yet", "No problem sets yet", "<table", "row-href.js"):
            assert content not in response.text, (query, content)


@pytest.mark.asyncio
async def test_listing_refusal_falls_back_to_the_access_note(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = await _judge(session, "refused")
    arena_class = await _class(session, judge)
    student = await _member(session, arena_class.id, "refused-student")

    async def _refuse(*args: Any, **kwargs: Any) -> None:
        raise ArenaProblemSetPermissionError("refused")

    monkeypatch.setattr(arena_student_problem_set_service, "list_student_problem_sets_paginated", _refuse)

    app = _build_app(session)
    async with _client(app, student) as client:
        response = await client.get(f"/classes/{arena_class.id}?tab=problem-sets")

    assert response.status_code == 200
    assert SETS_NOTE in response.text
    assert "No problem sets yet" not in response.text
    assert "<table" not in response.text


# --------------------------------------------------------------------------
# Way back from the problem-set detail (RF-06)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_problem_set_detail_returns_to_its_row_on_the_problem_sets_tab(session: AsyncSession) -> None:
    judge = await _judge(session, "back")
    arena_class = await _class(session, judge)
    problem_set = await _problem_set(session, judge, arena_class.id)
    student = await _member(session, arena_class.id, "back-student")

    app = _build_app(session)
    async with _client(app, student) as client:
        detail = await client.get(f"/classes/{arena_class.id}/my-problem-sets/{problem_set.id}")
        assert detail.status_code == 200
        back = f"http://testserver/classes/{arena_class.id}?tab=problem-sets#set-{problem_set.id}"
        assert _hrefs(detail, rf"/classes/{arena_class.id}(\?|$)") == [back]
        listing = await client.get(back)

    assert listing.status_code == 200
    assert 'data-class-detail-tab="problem-sets"' in listing.text
    assert f'id="set-{problem_set.id}"' in listing.text
    assert "highlight-row.js" in listing.text
