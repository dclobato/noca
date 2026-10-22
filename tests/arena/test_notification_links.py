#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the notification link resolver and every surface that renders it.

Destinations are resolved against the route table of the real Arena application,
so a renamed route, a changed path parameter or a dropped tab fails here rather
than leaving dead links in users' notification lists.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

import arena.main
from arena.routes.notifications import _serialize_notification
from arena.services.notification_links import (
    FALLBACK_ONLY_KINDS,
    LINKLESS_KINDS,
    NOTIFICATION_TARGETS,
    notification_row_url,
    notification_url,
)
from shared.enumerations import ARENA_NOTIFICATION_ICONS, ArenaNotificationKind
from shared.services.pagination_service import Pagination
from tests.arena import test_arena_user_profile_routes as profile_tests
from tests.arena.conftest import install_arena_templates
from tests.arena.test_arena_class_manage_routes import _class, _client, _judge
from tests.arena.test_arena_classes_routes import _build_app as _build_classes_app

_SUBMISSION = "0b5e3c1e-0000-4000-8000-000000000001"
_CLASS = "0b5e3c1e-0000-4000-8000-000000000002"
_PROBLEM = "0b5e3c1e-0000-4000-8000-000000000003"
_SET = "0b5e3c1e-0000-4000-8000-000000000004"
_LEGACY = "https://old-host.example/old-prefix/legacy"

#: One sample context per kind with a destination, and the path it must resolve to.
_EXPECTED: dict[ArenaNotificationKind, tuple[dict[str, Any], str]] = {
    ArenaNotificationKind.SUBMISSION_JUDGED: ({"submission_id": _SUBMISSION}, f"/submissions/{_SUBMISSION}"),
    ArenaNotificationKind.AI_REVIEW_COMPLETED: ({"submission_id": _SUBMISSION}, f"/submissions/{_SUBMISSION}"),
    ArenaNotificationKind.AI_REVIEW_FAILED: ({"submission_id": _SUBMISSION}, f"/submissions/{_SUBMISSION}"),
    ArenaNotificationKind.TEACHER_FEEDBACK_POSTED: ({"submission_id": _SUBMISSION}, f"/submissions/{_SUBMISSION}"),
    ArenaNotificationKind.BADGE_AWARDED: ({"badges": ["oneshot"]}, "/user/profile?tab=badges"),
    ArenaNotificationKind.CLASS_REGISTRATION_REQUEST: ({"class_id": _CLASS}, f"/classes/{_CLASS}/manage?tab=students"),
    ArenaNotificationKind.CLASS_REGISTRATION_APPROVED: ({"class_id": _CLASS}, f"/classes/{_CLASS}"),
    ArenaNotificationKind.CLASS_MEMBERSHIP_ADDED: ({"class_id": _CLASS}, f"/classes/{_CLASS}"),
    ArenaNotificationKind.CLASS_REGISTRATION_DENIED: ({}, "/classes/registered"),
    ArenaNotificationKind.CLASS_MEMBERSHIP_REMOVED: ({}, "/classes/registered"),
    ArenaNotificationKind.PROBLEM_REMOVAL_REQUEST: ({"problem_id": _PROBLEM}, f"/admin/problems/{_PROBLEM}/edit"),
    ArenaNotificationKind.CUSTOM_VALIDATOR_DISABLED: (
        {"problem_id": _PROBLEM, "judgment_id": "j"},
        f"/admin/problems/{_PROBLEM}/edit",
    ),
    ArenaNotificationKind.PROBLEM_RETIRED: ({"problem_id": _PROBLEM, "arena_number": 42}, "/problems/42"),
    ArenaNotificationKind.PROBLEM_SET_FEEDBACK_POSTED: (
        {"class_id": _CLASS, "problem_set_id": _SET, "student_id": "s"},
        f"/classes/{_CLASS}/my-problem-sets/{_SET}",
    ),
}


def _request(root_path: str = "", host: str = "arena.example") -> Request:
    """Build a request bound to the real Arena route table.

    Args:
        root_path: Public prefix the application is served under.
        host: Host header of the request.

    Returns:
        A request whose ``url_for`` resolves production route names.
    """
    return Request(
        {
            "type": "http",
            "app": arena.main.app,
            "router": arena.main.app.router,
            "method": "GET",
            "scheme": "https",
            "server": (host, 443),
            "root_path": root_path,
            "path": f"{root_path}/",
            "query_string": b"",
            "headers": [(b"host", host.encode())],
        }
    )


def _row(kind: ArenaNotificationKind | str, context: dict[str, Any] | None, target_url: str | None) -> dict[str, Any]:
    """Return a notification row mapping as the list queries produce it."""
    return {
        "id": uuid.uuid4().hex,
        "notification_kind": str(kind),
        "title": f"Title {kind}",
        "message": "Message",
        "target_url": target_url,
        "source_ref": None,
        "context": context,
        "read_at": None,
        "created_at": datetime(2026, 10, 14, 12, 0, tzinfo=UTC),
    }


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------


def test_every_kind_has_exactly_one_link_decision() -> None:
    """A new kind without an explicit decision must fail here."""
    groups = [set(NOTIFICATION_TARGETS), set(FALLBACK_ONLY_KINDS), set(LINKLESS_KINDS)]
    assert set().union(*groups) == set(ArenaNotificationKind)
    assert sum(len(group) for group in groups) == len(ArenaNotificationKind)


def test_expected_table_covers_every_derived_kind() -> None:
    """Every derived destination has a sample context in this module."""
    assert set(_EXPECTED) == set(NOTIFICATION_TARGETS)


# --------------------------------------------------------------------------
# Real routes, prefix and host
# --------------------------------------------------------------------------


@pytest.mark.parametrize("root_path", ["", "/noca"])
@pytest.mark.parametrize("kind", list(_EXPECTED), ids=str)
def test_derived_destination_resolves_against_real_routes(kind: ArenaNotificationKind, root_path: str) -> None:
    """Each kind resolves to its real route, prefixed once, without scheme or host."""
    context, expected = _EXPECTED[kind]

    url = notification_url(_request(root_path), kind, context, None)

    assert url == f"{root_path}{expected}"
    assert "://" not in url
    assert "arena.example" not in url


def test_required_context_keys_match_the_samples() -> None:
    """The sample contexts carry exactly what each destination needs, and dropping a key falls back."""
    for kind, (context, _expected) in _EXPECTED.items():
        keys = NOTIFICATION_TARGETS[kind].context_keys
        assert keys <= context.keys(), kind
        for key in keys:
            partial = {k: v for k, v in context.items() if k != key}
            assert notification_url(_request(), kind, partial, None) is None, (kind, key)


def test_derived_destination_wins_over_conflicting_legacy_url() -> None:
    """A valid context ignores a stored absolute URL from another host."""
    url = notification_url(_request(), ArenaNotificationKind.SUBMISSION_JUDGED, {"submission_id": _SUBMISSION}, _LEGACY)

    assert url == f"/submissions/{_SUBMISSION}"


# --------------------------------------------------------------------------
# Legacy fallback and linkless kinds
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "context",
    [
        None,
        {},
        {"submission_id": None},
        {"submission_id": ""},
        {"submission_id": "a/b"},
        {"submission_id": True},
        {"submission_id": ["x"]},
    ],
)
@pytest.mark.parametrize("legacy", [_LEGACY, "/submissions/old", None])
def test_incomplete_context_falls_back_to_stored_url(context: dict[str, Any] | None, legacy: str | None) -> None:
    """Missing or invalid context never raises; the stored URL is used as is."""
    url = notification_url(_request(), ArenaNotificationKind.SUBMISSION_JUDGED, context, legacy)

    assert url == legacy


@pytest.mark.parametrize(
    "arena_number",
    [0, -3, "", "12a", "١٢", True, None, 4.5, "9" * 4301, 2_147_483_648, "2147483648", "00000000001"],
)
def test_invalid_arena_number_falls_back(arena_number: Any) -> None:
    """Integer route parameters accept only positive integers or digit strings."""
    context = {"problem_id": _PROBLEM, "arena_number": arena_number}

    assert notification_url(_request(), ArenaNotificationKind.PROBLEM_RETIRED, context, _LEGACY) == _LEGACY


@pytest.mark.parametrize(("arena_number", "path"), [("42", "/problems/42"), (2_147_483_647, "/problems/2147483647")])
def test_arena_number_within_int32_is_accepted(arena_number: Any, path: str) -> None:
    """A stringified number and the largest identifier the route accepts both resolve."""
    url = notification_url(_request(), ArenaNotificationKind.PROBLEM_RETIRED, {"arena_number": arena_number}, None)

    assert url == path


@pytest.mark.parametrize("legacy", [_LEGACY, "/somewhere", None, ""])
def test_other_kind_uses_stored_url_only(legacy: str | None) -> None:
    """``OTHER`` has no derived destination; a stored URL is honoured when present."""
    url = notification_url(_request(), ArenaNotificationKind.OTHER, {"submission_id": _SUBMISSION}, legacy)

    assert url == (legacy or None)


def test_purged_problem_never_links() -> None:
    """A purged problem no longer exists, so even a residual URL is suppressed."""
    context = {"problem_id": _PROBLEM, "arena_number": 42}

    assert notification_url(_request(), ArenaNotificationKind.PROBLEM_PURGED, context, _LEGACY) is None


def test_unknown_kind_uses_stored_url() -> None:
    """A kind this code does not know about degrades to the legacy behaviour."""
    assert notification_url(_request(), "SOMETHING_NEW", {"submission_id": _SUBMISSION}, _LEGACY) == _LEGACY
    assert notification_url(_request(), "SOMETHING_NEW", None, None) is None


# --------------------------------------------------------------------------
# Every surface renders the same destination
# --------------------------------------------------------------------------

_SURFACE_ROWS = [
    *(_row(kind, context, _LEGACY) for kind, (context, _expected) in _EXPECTED.items()),
    _row(ArenaNotificationKind.TEACHER_FEEDBACK_POSTED, {"submission_id": _SUBMISSION}, None),
    _row(ArenaNotificationKind.CLASS_REGISTRATION_APPROVED, None, "https://old-host.example/classes/legacy"),
    _row(ArenaNotificationKind.PROBLEM_SET_FEEDBACK_POSTED, {"problem_set_id": _SET}, "/classes/c/my-problem-sets/s"),
    _row(ArenaNotificationKind.PROBLEM_PURGED, {"arena_number": 7}, _LEGACY),
    _row(ArenaNotificationKind.OTHER, None, "/custom"),
    _row(ArenaNotificationKind.OTHER, None, None),
]


def _render_partial(template: str, request: Request) -> str:
    """Render one notification list partial with the production template environment."""
    templates = install_arena_templates(FastAPI())
    source = f'{{% from "_macros.html" import render_icon with context %}}{{% include "{template}" %}}'
    return templates.env.from_string(source).render(
        request=request,
        current_user=None,
        notification_icons=ARENA_NOTIFICATION_ICONS,
        notifications=Pagination(items=_SURFACE_ROWS, page=1, per_page=len(_SURFACE_ROWS), total=len(_SURFACE_ROWS)),
    )


def _title_hrefs(rendered: str) -> list[str]:
    """Return the destination of each notification title link, in order."""
    return [
        href.replace("&amp;", "&")
        for href in re.findall(r'<a href="([^"]*)"\s+class="arena-notification-title"', rendered)
    ]


@pytest.mark.parametrize("root_path", ["", "/noca"])
def test_dropdown_and_both_profiles_link_identically(root_path: str) -> None:
    """The JSON dropdown, the user profile and the admin profile agree on every row."""
    request = _request(root_path)
    expected = [notification_row_url(request, row) for row in _SURFACE_ROWS]

    dropdown = [_serialize_notification(request, row, None)["target_url"] for row in _SURFACE_ROWS]  # type: ignore[arg-type]
    user_profile = _title_hrefs(_render_partial("users/_notifications_list.html", request))
    admin_profile = _title_hrefs(_render_partial("admin/_user_notifications_list.html", request))

    assert dropdown == expected
    assert user_profile == [url or "#" for url in expected]
    assert admin_profile == [url or "#" for url in expected]
    assert expected[len(_EXPECTED)] == f"{root_path}/submissions/{_SUBMISSION}"


# --------------------------------------------------------------------------
# Tabs are actually selected, not silently replaced by the default tab
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_badge_destination_opens_the_badges_tab(session: AsyncSession) -> None:
    """The profile page selects the badges tab for the derived destination."""
    user = await profile_tests._create_arena_user(session)
    url = notification_url(_request(), ArenaNotificationKind.BADGE_AWARDED, {}, None)
    app = profile_tests._build_arena_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set("arena_access_token", profile_tests._login_token(app, user))
        response = await client.get(url)

    assert response.status_code == 200
    assert re.search(r'id="badges-tab"[^>]*aria-selected="true"', response.text, re.DOTALL)


@pytest.mark.asyncio
async def test_registration_request_destination_opens_the_students_tab(session: AsyncSession) -> None:
    """The class management page selects the students tab for the derived destination."""
    judge = await _judge(session, "links")
    arena_class = await _class(session, judge)
    url = notification_url(
        _request(), ArenaNotificationKind.CLASS_REGISTRATION_REQUEST, {"class_id": arena_class.id}, None
    )
    app = _build_classes_app(session)

    async with _client(app, judge) as client:
        response = await client.get(url)

    assert response.status_code == 200
    assert 'data-class-manage-tab="students"' in response.text
