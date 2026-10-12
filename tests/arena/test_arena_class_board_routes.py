#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Management side of the class notice board: tab list, form and publication (issue #290).

Evidence for RF-01 and RT-04: the board is listed in the management tab only
when that tab is active, only the class teacher or an admin may publish, the
permanence confirmation is enforced by the backend, the options of later slices
cannot be smuggled in, and no path edits or deletes a notice.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_board_query_service
from shared.db_schema.arena import arena_class_announcements
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, notice_count, publish, recipients
from tests.arena.test_arena_class_manage_routes import _client, _hidden_fields, _hrefs, _query
from tests.arena.test_arena_classes_routes import _build_app

VALID = {"title": "Exam room", "body": "Room **12**.", "confirm_permanent": "on"}


async def _setup(session: AsyncSession, **class_kwargs: Any) -> tuple[Any, str, Any]:
    """Create a teacher, their class and one enrolled student, committed."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher, **class_kwargs)
    student = await make_user(session)
    await enroll(session, teacher, class_id, student)
    await session.commit()
    return teacher, class_id, student


def _forbid_board_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any board listing fail the test."""

    async def _must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the notice board was queried")

    monkeypatch.setattr(arena_class_board_query_service, "list_class_announcements_paginated", _must_not_run)


@pytest.mark.asyncio
async def test_board_tab_lists_notices_newest_first_with_the_publish_button(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)
    older = (await publish(session, teacher, class_id, title="Older notice")).announcement
    newer = (await publish(session, teacher, class_id, title="Newer notice", required=True)).announcement
    await session.commit()

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/manage?tab=board&back_page=3&back_search=alg")

    assert response.status_code == 200
    assert response.text.index("Newer notice") < response.text.index("Older notice")
    assert "No notices yet" not in response.text
    assert "Room" not in response.text and "Body of the notice." not in response.text  # no body in the list
    assert response.text.count("Required</span>") == 1
    new_links = _hrefs(response, r"/board/new")
    assert len(new_links) == 1 and _query(new_links[0]) == {"back_page": "3", "back_search": "alg"}
    links = _hrefs(response, rf"/classes/{class_id}/board/(?!new)[^/?]+(\?|$)")
    assert len([url for url in links if url.endswith("#notice-tracking")]) == 2  # the Viewed column
    rows = [url for url in links if not url.endswith("#notice-tracking")]  # notice links, not tracking
    assert [url.split("/board/")[1].split("?")[0] for url in rows[::2]] == [newer.id, older.id]
    assert all(_query(url) == {"origin": "manage", "back_page": "3", "back_search": "alg"} for url in rows)
    assert f'id="notice-{newer.id}"' in response.text
    for script in ("row-href.js", "highlight-row.js"):
        assert script in response.text


@pytest.mark.asyncio
async def test_board_tab_shows_empty_state_and_still_offers_publishing(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/manage?tab=board")

    assert "No notices yet" in response.text
    assert len(_hrefs(response, r"/board/new")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["details", "students", "problem-sets"])
async def test_other_tabs_never_query_the_board(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tab: str
) -> None:
    teacher, class_id, _student = await _setup(session)
    await publish(session, teacher, class_id, title="Hidden from other tabs")
    await session.commit()
    _forbid_board_query(monkeypatch)

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/manage?tab={tab}")

    assert response.status_code == 200
    assert "Hidden from other tabs" not in response.text


@pytest.mark.asyncio
async def test_board_tab_paginates_25_per_page_and_rows_remember_the_page(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)
    for index in range(27):
        await publish(session, teacher, class_id, title=f"Notice {index:02d}")
    await session.commit()

    app = _build_app(session)
    async with _client(app, teacher) as client:
        first = await client.get(f"/classes/{class_id}/manage?tab=board")
        second = await client.get(f"/classes/{class_id}/manage?tab=board&page=2")
        beyond = await client.get(f"/classes/{class_id}/manage?tab=board&page=99")

    assert first.text.count('class="arena-clickable-row"') == 25
    assert second.text.count('class="arena-clickable-row"') == 2
    assert "Notice 26" in first.text and "Notice 00" in second.text and "Notice 00" not in first.text
    assert {_query(url).get("page") for url in _hrefs(second, rf"/classes/{class_id}/board/(?!new)")} == {"2"}
    assert _hrefs(first, r"/manage\?tab=board&page=2")
    assert beyond.text.count('class="arena-clickable-row"') == 2
    # Fixed order: the list offers no sorting control.
    assert "sort=" not in first.text and "direction=" not in first.text


@pytest.mark.asyncio
async def test_form_is_for_the_class_teacher_or_an_admin_only(session: AsyncSession) -> None:
    teacher, class_id, student = await _setup(session)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)
    await session.commit()
    url = f"/classes/{class_id}/board/new"

    app = _build_app(session)
    for user, expected in ((teacher, 200), (admin, 200), (other_teacher, 403), (student, 403)):
        async with _client(app, user) as client:
            assert (await client.get(url, follow_redirects=False)).status_code == expected, user.role
    async with _client(app) as client:
        guest = await client.get(url, follow_redirects=False)
    assert guest.status_code == 303 and "/auth/login" in guest.headers["location"]
    async with _client(app, admin) as client:
        assert (await client.get("/classes/00000000-0000-0000-0000-000000000000/board/new")).status_code == 404


@pytest.mark.asyncio
async def test_form_offers_permanence_confirmation_compulsory_and_email_options(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/board/new?back_page=2")

    assert "This notice is permanent and cannot be edited or deleted." in response.text
    assert 'name="confirm_permanent"' in response.text
    assert 'id="announcement-form"' in response.text and 'id="announcement-body-editor"' in response.text
    assert "announcement-editor.js" in response.text
    assert 'name="required"' in response.text and "Compulsory notice" in response.text
    assert "checked" not in response.text.split('id="announcement-required"')[1].split(">")[0]
    assert 'name="send_email"' in response.text and "Also send by email" in response.text
    assert "checked" not in response.text.split('id="announcement-send-email"')[1].split(">")[0]
    assert _hidden_fields(response) == {"back_page": {"2"}}
    assert _hrefs(response, r"/manage\?tab=board&back_page=2")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN])
async def test_publication_stores_the_notice_and_returns_to_the_board_tab(
    session: AsyncSession, role: ArenaRole
) -> None:
    teacher, class_id, student = await _setup(
        session, starts_on=TODAY - timedelta(days=60), finishes_on=TODAY - timedelta(days=30)
    )
    publisher = teacher if role == ArenaRole.ARENA_JUDGE else await make_user(session, role, name="Root Admin")
    await session.commit()

    app = _build_app(session)
    async with _client(app, publisher) as client:
        response = await client.post(
            f"/classes/{class_id}/board", data={**VALID, "back_page": "4", "page": "2"}, follow_redirects=False
        )

    assert response.status_code == 303
    stored = (await session.execute(select(arena_class_announcements))).mappings().one()
    assert (stored["class_id"], stored["title"], stored["body"]) == (class_id, "Exam room", "Room **12**.")
    assert (stored["published_by_id"], stored["published_by_label"]) == (publisher.id, publisher.nome)
    assert set(await recipients(session, stored["id"])) == {student.id}
    location = response.headers["location"]
    assert location.endswith(f"#notice-{stored['id']}")
    assert _query(location) == {"tab": "board", "back_page": "4"}  # first page, where the new notice is


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"confirm_permanent": None}, "Confirm that the notice is permanent"),
        ({"title": " "}, "Title is required."),
        ({"body": ""}, "Body is required."),
    ],
)
async def test_refused_publication_keeps_the_draft_and_stores_nothing(
    session: AsyncSession, override: dict[str, str | None], message: str
) -> None:
    teacher, class_id, _student = await _setup(session)
    data = {key: value for key, value in {**VALID, **override}.items() if value is not None}

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.post(f"/classes/{class_id}/board", data=data, follow_redirects=False)

    assert response.status_code == 200
    assert message in response.text
    if data.get("body"):
        assert "Room **12**." in response.text
    assert await notice_count(session, class_id) == 0


@pytest.mark.asyncio
async def test_compulsory_option_is_stored_and_forged_fields_are_ignored(session: AsyncSession) -> None:
    teacher, class_id, student = await _setup(session)
    crafted = {**VALID, "required": "on", "email_requested": "on", "published_by_label": "Forged"}

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.post(f"/classes/{class_id}/board", data=crafted, follow_redirects=False)

    assert response.status_code == 303
    stored = (await session.execute(select(arena_class_announcements))).mappings().one()
    assert (stored["required"], stored["email_requested"]) == (True, False)
    assert stored["published_by_label"] == "Prof. Ada"
    assert (await recipients(session, stored["id"]))[student.id]["required"] is True


@pytest.mark.asyncio
async def test_publication_is_refused_to_everyone_else(session: AsyncSession) -> None:
    _teacher, class_id, student = await _setup(session)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    await session.commit()
    url = f"/classes/{class_id}/board"

    app = _build_app(session)
    for intruder in (other_teacher, student):
        async with _client(app, intruder) as client:
            assert (await client.post(url, data=VALID, follow_redirects=False)).status_code == 403
    async with _client(app) as client:
        guest = await client.post(url, data=VALID, follow_redirects=False)
    assert guest.status_code == 303 and "/auth/login" in guest.headers["location"]
    async with _client(app, admin) as client:
        missing = await client.post("/classes/00000000-0000-0000-0000-000000000000/board", data=VALID)
    assert missing.status_code == 404
    assert await notice_count(session, class_id) == 0


@pytest.mark.asyncio
async def test_no_route_edits_deletes_or_retracts_a_notice(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    notice = (await publish(session, teacher, class_id, title="Permanent")).announcement
    await session.commit()
    base = f"/classes/{class_id}/board"
    changed = {"title": "Changed", "body": "Changed", "confirm_permanent": "on"}

    app = _build_app(session)
    for user in (teacher, admin):
        async with _client(app, user) as client:
            for method in ("PUT", "PATCH", "DELETE", "POST"):
                response = await client.request(method, f"{base}/{notice.id}", data=changed)
                assert response.status_code == 405, method
            assert (await client.request("DELETE", base)).status_code == 405
            for suffix in ("edit", "delete", "retract", "update"):
                for method in ("GET", "POST"):
                    response = await client.request(method, f"{base}/{notice.id}/{suffix}", data=changed)
                    assert response.status_code == 404, (method, suffix)

    stored = (await session.execute(select(arena_class_announcements))).mappings().one()
    assert (stored["id"], stored["title"]) == (notice.id, "Permanent")
