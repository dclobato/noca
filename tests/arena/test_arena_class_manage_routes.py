#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the tabbed Arena class management page and its navigation context."""

from __future__ import annotations

import html
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_classes import ArenaClassRegistrationRequest
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_submissions import ArenaSubmission
from arena.models.arena_users import ArenaUser
from arena.routes import problem_sets as problem_sets_routes
from arena.services import (
    arena_class_detail_service,
    arena_problem_set_management_service,
    arena_problem_set_service,
)
from arena.services.arena_class_service import create_class
from shared.enumerations import ArenaRole
from tests.arena.test_arena_classes_routes import (
    TODAY,
    _build_app,
    _create_affiliation,
    _create_language,
    _create_problem,
    _create_user,
    _enroll,
    _token,
)

#: A context with non-default values on both lists at once: ``page``/``sort``/
#: ``direction`` belong to the tab list, ``back_*`` to the parent class list.
SET_CONTEXT = {
    "page": "3",
    "sort": "name",
    "direction": "asc",
    "back_page": "2",
    "back_search": "algo",
    "back_sort": "starts_on",
    "back_direction": "desc",
}


def _client(app: FastAPI, user: ArenaUser | None = None) -> AsyncClient:
    """Return a test client, logged in as ``user`` when one is given."""
    cookies = {"arena_access_token": _token(app, user)} if user is not None else None
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", cookies=cookies)


def _query(url: str) -> dict[str, str]:
    """Return the single-valued query parameters of a URL."""
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def _hrefs(response: Response, pattern: str) -> list[str]:
    """Return the unescaped ``href``/``data-href`` values matching a regex."""
    found = re.findall(r'(?:data-)?href="([^"]*)"', response.text)
    return [html.unescape(value) for value in found if re.search(pattern, html.unescape(value))]


def _hidden_fields(response: Response) -> dict[str, set[str]]:
    """Return every hidden input value on the page, grouped by field name."""
    fields: dict[str, set[str]] = {}
    for name, value in re.findall(r'<input type="hidden"\s+name="([^"]+)"\s+value="([^"]*)"', response.text):
        fields.setdefault(name, set()).add(html.unescape(value))
    return fields


async def _judge(session: AsyncSession, tag: str) -> ArenaUser:
    """Create a judge with a unique email."""
    return await _create_user(
        session, name=f"Judge {tag}", email=f"judge-{tag}@test.example", role=ArenaRole.ARENA_JUDGE
    )


async def _class(session: AsyncSession, judge: ArenaUser, name: str = "Managed Class", **kwargs: Any) -> Any:
    """Create and commit a running class owned by ``judge``."""
    arena_class = await create_class(
        session,
        actor_id=judge.id,
        actor_role=judge.role,
        name=name,
        starts_on=TODAY,
        finishes_on=TODAY + timedelta(days=10),
        **kwargs,
    )
    await session.commit()
    return arena_class


async def _problem_set(session: AsyncSession, judge: ArenaUser, class_id: str, name: str = "Week 1") -> Any:
    """Create and commit a problem set in a class."""
    problem_set = await arena_problem_set_service.create_problem_set(
        session, actor_id=judge.id, actor_role=judge.role, class_id=class_id, name=name
    )
    await session.commit()
    return problem_set


# --------------------------------------------------------------------------
# Authorization
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["manage", "members", "problem-sets"])
async def test_manage_page_and_legacy_urls_share_authorization(session: AsyncSession, suffix: str) -> None:
    owner = await _judge(session, "owner")
    other_judge = await _judge(session, "other")
    admin = await _create_user(session, name="Admin", email="admin-auth@test.example", role=ArenaRole.ARENA_ADMIN)
    student = await _create_user(session, name="Student", email="student-auth@test.example", role=ArenaRole.ARENA_USER)
    arena_class = await _class(session, owner)
    await _enroll(session, arena_class.id, student.id)
    await session.commit()
    url = f"/classes/{arena_class.id}/{suffix}"
    allowed_status = 200 if suffix == "manage" else 303

    app = _build_app(session)
    async with _client(app) as client:
        guest = await client.get(url, follow_redirects=False)
    assert guest.status_code == 303
    assert guest.headers["location"].startswith("http://testserver/auth/login")
    assert "next=" in guest.headers["location"]

    for user, expected in ((student, 403), (other_judge, 403), (owner, allowed_status), (admin, allowed_status)):
        async with _client(app, user) as client:
            response = await client.get(url, follow_redirects=False)
        assert response.status_code == expected, user.email_normalizado

    async with _client(app, owner) as client:
        missing = await client.get(f"/classes/{uuid.uuid4()}/{suffix}", follow_redirects=False)
    assert missing.status_code == 404
    # A student learns nothing about which classes exist: 403 comes before 404.
    async with _client(app, student) as client:
        hidden = await client.get(f"/classes/{uuid.uuid4()}/{suffix}", follow_redirects=False)
    assert hidden.status_code == 403


# --------------------------------------------------------------------------
# Tab selection
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", "students"),
        ("?tab=details", "students"),
        ("?tab=board", "board"),
        ("?tab=students", "students"),
        ("?tab=problem-sets", "problem-sets"),
        ("?tab=nope", "students"),
    ],
)
async def test_tab_parameter_selects_the_rendered_tab(session: AsyncSession, query: str, expected: str) -> None:
    judge = await _judge(session, "tabs")
    arena_class = await _class(session, judge, description="About graphs")

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(f"/classes/{arena_class.id}/manage{query}", follow_redirects=False)

    assert response.status_code == 200
    assert f'data-class-manage-tab="{expected}"' in response.text
    assert response.text.count('aria-current="page"') == 1
    markers = {
        "board": "No notices yet",
        "students": "data-student-autocomplete",
        "problem-sets": 'id="problem-set-create-modal"',
    }
    for tab, marker in markers.items():
        assert (marker in response.text) == (tab == expected), tab
    assert "arena-class-manage-details" in response.text
    assert "About graphs" in response.text
    assert "Basic data" not in response.text
    assert response.text.index("arena-class-manage-details") < response.text.index("arena-class-manage-nav")
    details_panel = response.text.split('aria-labelledby="class-manage-details-heading">', 1)[1].split("</section>", 1)[
        0
    ]
    assert "Managed Class" not in details_panel
    assert "Managed Class" in response.text
    assert "Back to classes" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["students", "problem-sets", "board"])
async def test_persistent_panel_shows_class_data_and_edit_entry(session: AsyncSession, tab: str) -> None:
    affiliation = await _create_affiliation(session, "Graph University")
    judge = await _create_user(
        session,
        name="Judge Details",
        email="judge-details@test.example",
        role=ArenaRole.ARENA_JUDGE,
        affiliation_id=affiliation.id,
    )
    student = await _create_user(session, name="S", email="s-details@test.example", role=ArenaRole.ARENA_USER)
    arena_class = await _class(session, judge, description="About graphs", allow_self_registration=True)
    await _enroll(session, arena_class.id, student.id)
    await session.commit()

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(f"/classes/{arena_class.id}/manage?back_page=2&tab={tab}")

    assert response.status_code == 200
    for expected in ("About graphs", "Running", "Judge Details", "Graph University", "Allowed", TODAY.isoformat()):
        assert expected in response.text
    assert _hrefs(response, r"/edit\?") == [f"http://testserver/classes/{arena_class.id}/edit?back_page=2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["board", "students", "problem-sets"])
async def test_only_the_active_tab_is_queried(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tab: str) -> None:
    judge = await _judge(session, "lazy")
    arena_class = await _class(session, judge)

    async def _must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an inactive tab was queried")

    if tab != "students":
        monkeypatch.setattr(arena_class_detail_service, "list_class_members_management_paginated", _must_not_run)
    if tab != "problem-sets":
        monkeypatch.setattr(arena_problem_set_management_service, "list_problem_sets_paginated", _must_not_run)

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(f"/classes/{arena_class.id}/manage?tab={tab}")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_tab_links_drop_list_state_and_keep_parent_state(session: AsyncSession) -> None:
    judge = await _judge(session, "links")
    arena_class = await _class(session, judge)
    params = "&".join(f"{key}={value}" for key, value in SET_CONTEXT.items())

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(f"/classes/{arena_class.id}/manage?tab=problem-sets&{params}")

    assert response.status_code == 200
    back_only = {key: value for key, value in SET_CONTEXT.items() if key.startswith("back_")}
    tab_links = _hrefs(response, rf"/classes/{arena_class.id}/manage(\?|$)")
    by_tab = {_query(link).get("tab", "students"): _query(link) for link in tab_links if "page" not in _query(link)}
    assert set(by_tab) == {"board", "students", "problem-sets"}
    for tab, query in by_tab.items():
        query.pop("tab", None)
        assert query == back_only, tab
    # The way back converts back_* into the parent list's own parameters.
    (back_link,) = _hrefs(response, r"/classes/manage\?")
    assert _query(back_link) == {"page": "2", "search": "algo", "sort": "starts_on", "direction": "desc"}
    assert back_link.endswith(f"#class-{arena_class.id}")
    # Sorting and paging stay inside the active tab and keep both contexts.
    sort_link = next(link for link in _hrefs(response, r"sort=starts_on&direction=asc"))
    assert _query(sort_link) == {
        **back_only,
        "tab": "problem-sets",
        "sort": "starts_on",
        "direction": "asc",
        "page": "1",
    }


@pytest.mark.asyncio
async def test_default_valued_context_is_left_out_of_urls(session: AsyncSession) -> None:
    judge = await _judge(session, "defaults")
    arena_class = await _class(session, judge)

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(
            f"/classes/{arena_class.id}/manage?tab=problem-sets&page=1&sort=deadline&direction=desc"
            "&back_page=1&back_sort=name&back_direction=asc"
        )

    assert _hrefs(response, r"/problem-sets/report") == [
        f"http://testserver/classes/{arena_class.id}/problem-sets/report"
    ]
    assert _hrefs(response, r"/classes/manage#") == [f"http://testserver/classes/manage#class-{arena_class.id}"]


# --------------------------------------------------------------------------
# Class lists: the `direction` parameter and the clickable manage list
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("list_name", ["manage", "open", "registered"])
async def test_class_lists_honor_direction(session: AsyncSession, list_name: str) -> None:
    affiliation = await _create_affiliation(session)
    judge = await _create_user(
        session, name="Judge", email="judge-dir@test.example", role=ArenaRole.ARENA_JUDGE, affiliation_id=affiliation.id
    )
    student = await _create_user(
        session,
        name="Student",
        email="student-dir@test.example",
        role=ArenaRole.ARENA_USER,
        affiliation_id=affiliation.id,
    )
    alpha = await _class(session, judge, "Alpha Class", allow_self_registration=True)
    zeta = await _class(session, judge, "Zeta Class", allow_self_registration=True)
    if list_name == "registered":
        await _enroll(session, alpha.id, student.id)
        await _enroll(session, zeta.id, student.id)
        await session.commit()
    viewer = judge if list_name == "manage" else student

    app = _build_app(session)
    async with _client(app, viewer) as client:
        ascending = await client.get(f"/classes/{list_name}?sort=name&direction=asc")
        descending = await client.get(f"/classes/{list_name}?sort=name&direction=desc")

    assert ascending.status_code == descending.status_code == 200
    assert ascending.text.index("Alpha Class") < ascending.text.index("Zeta Class")
    assert descending.text.index("Zeta Class") < descending.text.index("Alpha Class")
    # Header links and the filter form speak `direction`, never the old `dir`.
    assert "direction=asc" in html.unescape(descending.text)
    assert 'name="direction" value="desc"' in descending.text
    assert "dir=" not in html.unescape(descending.text).replace("direction=", "")
    assert 'name="dir"' not in descending.text


@pytest.mark.asyncio
async def test_manage_list_rows_carry_the_list_state(session: AsyncSession) -> None:
    judge = await _judge(session, "rows")
    arena_class = await _class(session, judge, "Algorithms")

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.get("/classes/manage?search=Algo&sort=starts_on&direction=desc")
        empty = await client.get("/classes/manage?search=nothing-matches")

    (row_link,) = _hrefs(response, rf"/classes/{arena_class.id}/manage")
    assert _query(row_link) == {"back_search": "Algo", "back_sort": "starts_on", "back_direction": "desc"}
    assert "No matching classes" in empty.text
    assert 'colspan="3"' in empty.text


@pytest.mark.asyncio
async def test_manage_list_keeps_teacher_column_for_admins(session: AsyncSession) -> None:
    judge = await _judge(session, "admincol")
    admin = await _create_user(session, name="Admin", email="admin-col@test.example", role=ArenaRole.ARENA_ADMIN)
    await _class(session, judge, "Admin Seen")

    app = _build_app(session)
    async with _client(app, admin) as client:
        response = await client.get("/classes/manage")
        empty = await client.get("/classes/manage?search=nothing-matches")

    assert "Assigned teacher" in response.text
    assert "Judge admincol" in response.text
    assert 'colspan="4"' in empty.text


# --------------------------------------------------------------------------
# Class create / edit
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_class_create_opens_students_tab_and_cancel_returns_to_list(session: AsyncSession) -> None:
    judge = await _judge(session, "create")

    app = _build_app(session)
    async with _client(app, judge) as client:
        form = await client.get("/classes/new")
        created = await client.post(
            "/classes/new",
            data={
                "name": "Fresh Class",
                "starts_on": TODAY.isoformat(),
                "finishes_on": (TODAY + timedelta(days=5)).isoformat(),
                "teacher_id": judge.id,
            },
            follow_redirects=False,
        )

    # Back and Cancel of the creation form still lead to the class list.
    assert len(_hrefs(form, r"/classes/manage$")) >= 2
    assert _hrefs(form, r"/classes/[0-9a-f-]{36}/manage") == []
    assert created.status_code == 303
    assert re.fullmatch(r"http://testserver/classes/[0-9a-f-]{36}/manage", created.headers["location"])


@pytest.mark.asyncio
async def test_class_edit_returns_to_students_tab_with_parent_state(session: AsyncSession) -> None:
    judge = await _judge(session, "edit")
    arena_class = await _class(session, judge)
    back = {"back_page": "2", "back_search": "algo"}
    manage_url = f"http://testserver/classes/{arena_class.id}/manage?back_page=2&back_search=algo"
    valid = {
        "name": "Renamed Class",
        "starts_on": TODAY.isoformat(),
        "finishes_on": (TODAY + timedelta(days=10)).isoformat(),
        "teacher_id": judge.id,
    }

    app = _build_app(session)
    async with _client(app, judge) as client:
        form = await client.get(f"/classes/{arena_class.id}/edit?back_page=2&back_search=algo")
        refused = await client.post(f"/classes/{arena_class.id}/edit", data={**valid, **back, "name": " "})
        saved = await client.post(f"/classes/{arena_class.id}/edit", data={**valid, **back}, follow_redirects=False)

    # Back and Cancel both lead to the default management tab.
    assert _hrefs(form, rf"/classes/{arena_class.id}/manage") == [manage_url, manage_url]
    assert _hidden_fields(form)["back_page"] == {"2"}
    assert refused.status_code == 200
    assert "Class name must not be empty." in refused.text
    assert _hidden_fields(refused)["back_search"] == {"algo"}
    assert saved.status_code == 303
    assert saved.headers["location"] == manage_url


@pytest.mark.asyncio
async def test_class_edit_truncation_confirmation_keeps_parent_state(session: AsyncSession) -> None:
    judge = await _judge(session, "truncate")
    arena_class = await _class(session, judge)
    problem_set = await _problem_set(session, judge, arena_class.id, "Long Running Set")
    now = datetime.now(UTC)
    await arena_problem_set_service.set_problem_set_schedule(
        session,
        actor_id=judge.id,
        actor_role=judge.role,
        set_id=problem_set.id,
        starts_on=now + timedelta(hours=1),
        deadline=now + timedelta(days=8),
        now=now,
    )
    await session.commit()
    data = {
        "name": "Managed Class",
        "starts_on": TODAY.isoformat(),
        "finishes_on": (TODAY + timedelta(days=2)).isoformat(),
        "teacher_id": judge.id,
        "back_page": "4",
    }

    app = _build_app(session)
    async with _client(app, judge) as client:
        warning = await client.post(f"/classes/{arena_class.id}/edit", data=data)
        confirmed = await client.post(
            f"/classes/{arena_class.id}/edit", data={**data, "confirm_truncate": "true"}, follow_redirects=False
        )

    assert warning.status_code == 200
    assert "Long Running Set" in warning.text
    assert _hidden_fields(warning)["confirm_truncate"] == {"true"}
    assert _hidden_fields(warning)["back_page"] == {"4"}
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == f"http://testserver/classes/{arena_class.id}/manage?back_page=4"


# --------------------------------------------------------------------------
# Students tab actions
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_student_actions_return_to_students_tab_with_context(session: AsyncSession) -> None:
    judge = await _judge(session, "members")
    new_student = await _create_user(session, name="New", email="new-m@test.example", role=ArenaRole.ARENA_USER)
    member = await _create_user(session, name="Member", email="member-m@test.example", role=ArenaRole.ARENA_USER)
    approved = await _create_user(session, name="Approved", email="ok-m@test.example", role=ArenaRole.ARENA_USER)
    denied = await _create_user(session, name="Denied", email="no-m@test.example", role=ArenaRole.ARENA_USER)
    arena_class = await _class(session, judge, allow_self_registration=True)
    await _enroll(session, arena_class.id, member.id)
    requests = []
    for user in (approved, denied):
        reg_request = ArenaClassRegistrationRequest(class_id=arena_class.id, user_id=user.id, status="PENDING")
        session.add(reg_request)
        requests.append(reg_request)
    await session.commit()
    approve_id, deny_id = (reg_request.id for reg_request in requests)
    context = {"page": "2", "sort": "registered_at", "direction": "desc", "back_page": "3", "back_search": "algo"}
    tab_url = (
        f"http://testserver/classes/{arena_class.id}/manage"
        "?page=2&sort=registered_at&direction=desc&back_page=3&back_search=algo"
    )

    app = _build_app(session)
    async with _client(app, judge) as client:
        page = await client.get(tab_url)
        added = await client.post(
            f"/classes/{arena_class.id}/members",
            data={**context, "student_ids": new_student.id},
            follow_redirects=False,
        )
        removed = await client.post(
            f"/classes/{arena_class.id}/members/{member.id}/remove", data=context, follow_redirects=False
        )
        approval = await client.post(
            f"/classes/registration-requests/{approve_id}/approve",
            data={**context, "class_id": arena_class.id},
            follow_redirects=False,
        )
        denial = await client.post(
            f"/classes/registration-requests/{deny_id}/deny",
            data={**context, "class_id": arena_class.id, "reason": "full"},
            follow_redirects=False,
        )

    # Every form of the tab submits both the tab list state and the parent state.
    fields = _hidden_fields(page)
    assert fields["sort"] == {"registered_at"}
    assert fields["direction"] == {"desc"}
    assert fields["back_page"] == {"3"}
    assert fields["back_search"] == {"algo"}
    assert 'id="students"' in page.text
    for response, fragment in (
        (added, "students"),
        (removed, f"user-{member.id}"),
        (approval, f"request-{approve_id}"),
        (denial, f"request-{deny_id}"),
    ):
        assert response.status_code == 303
        assert response.headers["location"] == f"{tab_url}#{fragment}"


# --------------------------------------------------------------------------
# Problem-sets tab actions
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_problem_set_creation_keeps_context_on_success_and_on_refusal(session: AsyncSession) -> None:
    judge = await _judge(session, "pscreate")
    arena_class = await _class(session, judge)
    await _problem_set(session, judge, arena_class.id, "Existing Set")

    app = _build_app(session)
    async with _client(app, judge) as client:
        refused = await client.post(
            f"/classes/{arena_class.id}/problem-sets",
            data={
                **SET_CONTEXT,
                "page": "1",
                "name": "Broken Set",
                "description": "kept notes",
                "starts_on": "garbage",
            },
            follow_redirects=False,
        )
        created = await client.post(
            f"/classes/{arena_class.id}/problem-sets",
            data={**SET_CONTEXT, "name": "Brand New Set"},
            follow_redirects=False,
        )

    # A refusal renders the management page itself, on the problem-sets tab,
    # with the modal flagged to reopen around the message and the typed values.
    assert refused.status_code == 200
    assert 'data-class-manage-tab="problem-sets"' in refused.text
    assert "data-show-on-load" in refused.text
    assert 'class="alert alert-danger' in refused.text
    assert 'value="Broken Set"' in refused.text
    assert "kept notes" in refused.text
    assert "Existing Set" in refused.text
    fields = _hidden_fields(refused)
    assert fields["sort"] == {"name"}
    assert fields["back_search"] == {"algo"}
    # Sort links are built from the tab URL, not from the POST URL.
    assert _hrefs(refused, r"/problem-sets\?") == []

    assert created.status_code == 303
    location = created.headers["location"]
    assert re.match(rf"http://testserver/classes/{arena_class.id}/problem-sets/[0-9a-f-]{{36}}/problems\?", location)
    assert _query(location) == SET_CONTEXT


@pytest.mark.asyncio
async def test_problem_set_delete_returns_to_tab_with_context(session: AsyncSession) -> None:
    judge = await _judge(session, "psdelete")
    arena_class = await _class(session, judge)
    problem_set = await _problem_set(session, judge, arena_class.id)
    url = f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/delete"

    app = _build_app(session)
    async with _client(app, judge) as client:
        page = await client.get(f"/classes/{arena_class.id}/manage?tab=problem-sets&back_page=2")
        wrong = await client.post(url, data={**SET_CONTEXT, "password": "wrong"}, follow_redirects=False)
        deleted = await client.post(url, data={**SET_CONTEXT, "password": "StrongPass1!"}, follow_redirects=False)

    assert f'id="set-{problem_set.id}"' in page.text
    assert _hidden_fields(page)["back_page"] == {"2"}
    for response in (wrong, deleted):
        assert response.status_code == 303
        location = response.headers["location"]
        assert urlsplit(location).path == f"/classes/{arena_class.id}/manage"
        assert _query(location) == {**SET_CONTEXT, "tab": "problem-sets"}
        assert "#" not in location


# --------------------------------------------------------------------------
# Legacy URLs
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("suffix", "tab"), [("members", "students"), ("problem-sets", "problem-sets")])
async def test_legacy_list_urls_redirect_to_their_tab(session: AsyncSession, suffix: str, tab: str) -> None:
    judge = await _judge(session, "legacy")
    arena_class = await _class(session, judge)

    app = _build_app(session)
    async with _client(app, judge) as client:
        bare = await client.get(f"/classes/{arena_class.id}/{suffix}", follow_redirects=False)
        with_query = await client.get(
            f"/classes/{arena_class.id}/{suffix}?page=2&sort=name&direction=desc&tab=details", follow_redirects=False
        )
        followed = await client.get(f"/classes/{arena_class.id}/{suffix}?page=1", follow_redirects=True)

    assert bare.status_code == 303
    assert bare.headers["location"] == f"http://testserver/classes/{arena_class.id}/manage?tab={tab}"
    assert with_query.status_code == 303
    location = with_query.headers["location"]
    assert urlsplit(location).path == f"/classes/{arena_class.id}/manage"
    # The query survives; the tab is the one the old URL stood for.
    assert _query(location) == {"page": "2", "sort": "name", "direction": "desc", "tab": tab}
    # No fragment of its own, so the browser re-applies the one it holds.
    assert "#" not in location
    assert followed.status_code == 200
    assert f'data-class-manage-tab="{tab}"' in followed.text


@pytest.mark.asyncio
async def test_registration_request_notification_targets_students_tab(session: AsyncSession) -> None:
    affiliation = await _create_affiliation(session)
    judge = await _create_user(
        session,
        name="Judge",
        email="judge-notif@test.example",
        role=ArenaRole.ARENA_JUDGE,
        affiliation_id=affiliation.id,
    )
    student = await _create_user(
        session, name="Asker", email="asker@test.example", role=ArenaRole.ARENA_USER, affiliation_id=affiliation.id
    )
    arena_class = await _class(session, judge, allow_self_registration=True)

    app = _build_app(session)
    async with _client(app, student) as client:
        response = await client.post(f"/classes/{arena_class.id}/request-registration", follow_redirects=False)

    assert response.status_code == 303
    members_url = app.state.email_service.send_email.call_args.kwargs["text_body"]
    assert f"/classes/{arena_class.id}/manage" in members_url
    assert "tab=students" not in members_url


# --------------------------------------------------------------------------
# Problem-set chain: manage problems, reports, drill-down, feedback
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_problem_set_chain_carries_context_both_ways(session: AsyncSession) -> None:
    judge = await _judge(session, "chain")
    student = await _create_user(session, name="Chain Student", email="chain-s@test.example", role=ArenaRole.ARENA_USER)
    arena_class = await _class(session, judge)
    await _enroll(session, arena_class.id, student.id)
    problem = await _create_problem(session, judge, title="Chain Problem")
    problem_set = await _problem_set(session, judge, arena_class.id)
    await arena_problem_set_service.add_problems_to_set(
        session, actor_id=judge.id, actor_role=judge.role, set_id=problem_set.id, refs=[problem.id]
    )
    session.add(
        ArenaSubmission(
            id=str(uuid.uuid4()),
            user_id=student.id,
            problem_id=problem.id,
            language_id=(await _create_language(session)).id,
            source_code="x",
            source_hash="0" * 64,
            source_size_bytes=1,
            problem_set_id=problem_set.id,
        )
    )
    await session.commit()
    params = "&".join(f"{key}={value}" for key, value in SET_CONTEXT.items())
    base = f"/classes/{arena_class.id}/problem-sets"
    set_base = f"{base}/{problem_set.id}"
    tab_query = {**SET_CONTEXT, "tab": "problem-sets"}

    app = _build_app(session)
    async with _client(app, judge) as client:
        tab = await client.get(f"/classes/{arena_class.id}/manage?tab=problem-sets&sort=name&direction=asc&back_page=2")
        manage = await client.get(f"{set_base}/problems?{params}")
        report = await client.get(f"{set_base}/report?{params}")
        student_report = await client.get(f"{set_base}/report/student/{student.id}?{params}")
        full_report = await client.get(f"{base}/report?{params}")
        batch = await client.get(f"{set_base}/problems/{problem.id}/batch-feedback?{params}")
        feedback_removed = await client.post(
            f"{set_base}/report/student/{student.id}/feedback/remove", data=SET_CONTEXT, follow_redirects=False
        )
        feedback_refused = await client.post(
            f"{set_base}/report/student/{student.id}/feedback", data={**SET_CONTEXT, "feedback": " "}
        )
        posts = {
            "schedule": await client.post(f"{set_base}/schedule", data=SET_CONTEXT, follow_redirects=False),
            "add": await client.post(f"{set_base}/problems", data=SET_CONTEXT, follow_redirects=False),
            "remove": await client.post(
                f"{set_base}/problems/{problem.id}/remove", data=SET_CONTEXT, follow_redirects=False
            ),
            "batch": await client.post(
                f"{set_base}/problems/{problem.id}/batch-feedback", data=SET_CONTEXT, follow_redirects=False
            ),
        }

    # Tab -> manage problems / report / full report.
    for pattern in (rf"{set_base}/problems\?", rf"{set_base}/report\?", rf"{base}/report\?"):
        (link,) = _hrefs(tab, pattern)
        assert _query(link) == {"sort": "name", "direction": "asc", "back_page": "2"}

    # Manage problems and the set report return to the tab, on the set's row.
    for page in (manage, report):
        assert page.status_code == 200
        (back,) = _hrefs(page, rf"/classes/{arena_class.id}/manage\?")
        assert _query(back) == tab_query
        assert back.endswith(f"#set-{problem_set.id}")
    (full_back,) = _hrefs(full_report, rf"/classes/{arena_class.id}/manage\?")
    assert _query(full_back) == tab_query

    # Report -> student drill-down -> report.
    (drill_down,) = set(_hrefs(report, rf"{set_base}/report/student/{student.id}"))
    assert _query(drill_down) == SET_CONTEXT
    assert student_report.status_code == 200
    (report_back,) = _hrefs(student_report, rf"{set_base}/report\?")
    assert _query(report_back) == SET_CONTEXT
    assert _hidden_fields(student_report)["back_search"] == {"algo"}

    # Batch feedback returns to manage problems; every POST keeps the context.
    assert batch.status_code == 200
    (batch_back,) = _hrefs(batch, rf"{set_base}/problems\?")
    assert _query(batch_back) == SET_CONTEXT
    assert _hidden_fields(manage)["back_sort"] == {"starts_on"}
    for name, response in posts.items():
        assert response.status_code == 303, name
        location = response.headers["location"]
        assert urlsplit(location).path == f"{set_base}/problems", name
        assert _query(location) == SET_CONTEXT, name
    assert feedback_removed.status_code == 303
    assert urlsplit(feedback_removed.headers["location"]).path == f"{set_base}/report/student/{student.id}"
    assert _query(feedback_removed.headers["location"]) == SET_CONTEXT
    # A refused feedback re-renders the drill-down with the context still in its forms.
    assert feedback_refused.status_code == 200
    assert _hidden_fields(feedback_refused)["back_page"] == {"2"}
    (refused_back,) = _hrefs(feedback_refused, rf"{set_base}/report\?")
    assert _query(refused_back) == SET_CONTEXT


@pytest.mark.asyncio
async def test_problem_set_reopen_keeps_context(session: AsyncSession) -> None:
    judge = await _judge(session, "reopen")
    admin = await _create_user(session, name="Admin", email="admin-reopen@test.example", role=ArenaRole.ARENA_ADMIN)
    arena_class = await _class(session, judge)
    problem_set = await _problem_set(session, judge, arena_class.id)
    set_base = f"/classes/{arena_class.id}/problem-sets/{problem_set.id}"

    app = _build_app(session)
    async with _client(app, admin) as client:
        # An empty reason is refused with a flash; the redirect is the same as on success.
        response = await client.post(f"{set_base}/reopen", data={**SET_CONTEXT, "reason": ""}, follow_redirects=False)

    assert response.status_code == 303
    assert urlsplit(response.headers["location"]).path == f"{set_base}/problems"
    assert _query(response.headers["location"]) == SET_CONTEXT


@pytest.mark.asyncio
async def test_problem_set_delete_lockout_page_returns_to_tab_with_context(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = await _judge(session, "pslock")
    arena_class = await _class(session, judge)
    set_id = (await _problem_set(session, judge, arena_class.id)).id
    class_id = arena_class.id

    async def _locked(*args: Any, **kwargs: Any) -> tuple[str, int]:
        return "identity", 120

    monkeypatch.setattr(problem_sets_routes, "check_verification_throttle", _locked)

    app = _build_app(session)
    async with _client(app, judge) as client:
        response = await client.post(
            f"/classes/{class_id}/problem-sets/{set_id}/delete",
            data={**SET_CONTEXT, "password": "StrongPass1!"},
            follow_redirects=False,
        )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "120"
    # The lockout page goes back to the tab the teacher came from, not to the bare legacy URL.
    (back,) = _hrefs(response, rf"/classes/{class_id}/manage\?")
    assert _query(back) == {**SET_CONTEXT, "tab": "problem-sets"}
    assert _hrefs(response, r"/problem-sets$") == []
    # Nothing was deleted for a locked actor holding the right password.
    session.expire_all()
    assert await session.get(ArenaProblemSet, set_id) is not None
