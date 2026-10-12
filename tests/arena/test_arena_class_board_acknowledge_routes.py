#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Compulsory class notices in the mandatory pop-up, and their acknowledge route (issue #292).

The application is the class test app with the real
``load_pending_required_announcement`` registered app-wide, as ``arena/main.py``
does, plus the platform announcement router, so the pop-up is exercised through
the production dependency, template global, ``_base.html`` and partial.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.dependencies.required_announcements import load_pending_required_announcement
from arena.routes.announcements import router as arena_announcements_router
from shared.enumerations import AnnouncementDomain, ArenaRole
from shared.services.announcement_service import create_announcement
from tests.arena.class_board_helpers import TODAY, enroll, make_class, make_user, publish, recipients, remove
from tests.arena.test_arena_class_manage_routes import _client
from tests.arena.test_arena_classes_routes import _build_app

_MODAL = 'id="announcement-required-modal"'
_BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
_PAGE = "/legal/terms"
_ON = {"acknowledge": "on"}


def _app(session: AsyncSession) -> FastAPI:
    """Build the class app with the app-wide pop-up dependency and the platform board."""
    app = _build_app(session, dependencies=[Depends(load_pending_required_announcement)])
    app.include_router(arena_announcements_router)
    return app


async def _setup(session: AsyncSession) -> tuple[Any, str, Any]:
    """Create a teacher, their class and one enrolled, activated student, committed."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(session, teacher)
    student = await make_user(session)
    student.dta_ativacao_conta = datetime(2026, 1, 1, tzinfo=UTC)
    await enroll(session, teacher, class_id, student)
    await session.commit()
    return teacher, class_id, student


async def _compulsory(session: AsyncSession, teacher: Any, class_id: str, title: str = "Exam room") -> Any:
    """Publish and commit a compulsory notice."""
    notice = (await publish(session, teacher, class_id, title=title, body="Room **12**.", required=True)).announcement
    await session.commit()
    return notice


def _modal(response: Response) -> str:
    """Return the markup of the pop-up, or an empty string when the page has none."""
    if _MODAL not in response.text:
        return ""
    return response.text.split(_MODAL, 1)[1].split("</form>", 1)[0]


async def _row(session: AsyncSession, notice_id: str, user_id: str) -> Any:
    """Return one recipient row."""
    return (await recipients(session, notice_id))[user_id]


@pytest.mark.asyncio
async def test_pop_up_shows_a_class_notice_with_its_origin_and_endpoints(session: AsyncSession) -> None:
    """RF-06/RT-05: origin visible, combined count, endpoints of the class source."""
    teacher, class_id, student = await _setup(session)
    notice = await _compulsory(session, teacher, class_id)
    await _compulsory(session, teacher, class_id, title="Second notice")
    await publish(session, teacher, class_id, title="Common notice")
    await session.commit()

    async with _client(_app(session), student) as client:
        modal = _modal(await client.get(_PAGE, headers=_BROWSER))

    base = f"http://testserver/classes/{class_id}/board/{notice.id}"
    assert "Mandatory notice — class Class " in modal and "Exam room" in modal
    assert 'data-notice-origin="class"' in modal
    assert f'data-view-url="{base}/view"' in modal
    assert f'action="{base}/acknowledge"' in modal
    assert "1 of 2" in modal and "Published by Prof. Ada" in modal
    assert 'data-noca-markdown="announcement-required-src"' in modal and "Room **12**." in modal
    assert "Second notice" not in modal and "Common notice" not in modal


@pytest.mark.asyncio
async def test_platform_notice_has_no_view_url_and_counts_with_the_class_ones(session: AsyncSession) -> None:
    """RF-06: a platform announcement published first is shown first, total over both sources."""
    teacher, class_id, student = await _setup(session)
    platform = await create_announcement(
        session,
        domain=AnnouncementDomain.ARENA,
        title="Platform rules",
        body="Read.",
        required=True,
        published_by_id="admin-1",
        published_by_label="root@test.example",
    )
    await session.commit()
    notice = await _compulsory(session, teacher, class_id)

    app = _app(session)
    async with _client(app, student) as client:
        first = _modal(await client.get(_PAGE, headers=_BROWSER))
        crossed = [
            await client.post(f"/announcements/{notice.id}/acknowledge", data=_ON),
            await client.post(f"/classes/{class_id}/board/{platform.id}/acknowledge", data=_ON),
        ]
        done = await client.post(
            f"/announcements/{platform.id}/acknowledge", data=_ON, headers={"Referer": f"http://testserver{_PAGE}"}
        )
        second = _modal(await client.get(_PAGE, headers=_BROWSER))

    assert "Mandatory announcement — Arena" in first and "Platform rules" in first
    assert 'data-notice-origin="global"' in first and "data-view-url" not in first
    assert f'action="http://testserver/announcements/{platform.id}/acknowledge"' in first and "1 of 2" in first
    assert [response.status_code for response in crossed] == [404, 404]
    assert done.status_code == 303
    assert "Exam room" in second and "1 of" not in second
    assert (await _row(session, notice.id, student.id))["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_rendering_records_no_view_and_only_the_view_call_of_the_shown_notice_does(
    session: AsyncSession,
) -> None:
    """RF-04: preparing the page marks nothing; the shown notice alone is marked by its own call."""
    teacher, class_id, student = await _setup(session)
    shown = await _compulsory(session, teacher, class_id)
    queued = await _compulsory(session, teacher, class_id, title="Queued")

    async with _client(_app(session), student) as client:
        page = await client.get(_PAGE, headers=_BROWSER)
        before = [(await _row(session, notice.id, student.id))["first_viewed_at"] for notice in (shown, queued)]
        view_url = re.search(r'data-view-url="([^"]+)"', page.text)
        assert view_url is not None
        reported = await client.post(view_url.group(1))

    assert before == [None, None]
    assert reported.status_code == 204
    assert (await _row(session, shown.id, student.id))["first_viewed_at"] is not None
    assert (await _row(session, queued.id, student.id))["first_viewed_at"] is None
    assert (await _row(session, shown.id, student.id))["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_acknowledging_advances_the_queue_and_not_acknowledging_brings_it_back(session: AsyncSession) -> None:
    """RF-06: explicit, persistent, idempotent; next notice and total recomputed."""
    teacher, class_id, student = await _setup(session)
    first = await _compulsory(session, teacher, class_id, title="First")
    await _compulsory(session, teacher, class_id, title="Second")
    url = f"/classes/{class_id}/board/{first.id}/acknowledge"
    back = {"Referer": f"http://testserver{_PAGE}?x=1"}

    async with _client(_app(session), student) as client:
        again = [_modal(await client.get(_PAGE, headers=_BROWSER)) for _ in range(2)]
        unchecked = await client.post(url, data={}, headers=back)
        still_pending = (await _row(session, first.id, student.id))["acknowledged_at"]
        done = await client.post(url, data=_ON, headers=back)
        stamped = await _row(session, first.id, student.id)
        repeated = await client.post(url, data=_ON, headers=back)
        after = _modal(await client.get(_PAGE, headers=_BROWSER))

    assert all("First" in modal and "1 of 2" in modal for modal in again)
    assert unchecked.status_code == 400 and still_pending is None
    assert done.status_code == 303 and done.headers["location"] == f"{_PAGE}?x=1"
    assert stamped["acknowledged_at"] is not None and stamped["first_viewed_at"] == stamped["acknowledged_at"]
    assert repeated.status_code == 303
    assert dict(await _row(session, first.id, student.id)) == dict(stamped)
    assert "Second" in after and "First" not in after and "1 of" not in after


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "headers", "expected"),
    [
        (_PAGE, _BROWSER, True),
        (_PAGE, {**_BROWSER, "HX-Request": "true"}, False),
        (_PAGE, {"Accept": "application/json"}, False),
        (_PAGE, {"Accept": "text/event-stream"}, False),
        (_PAGE, {"Accept": "*/*"}, False),
        ("/auth/login", _BROWSER, False),
    ],
)
async def test_class_notices_pop_up_only_on_browser_page_loads_outside_auth(
    session: AsyncSession, sql_statements: list[str], path: str, headers: dict[str, str], expected: bool
) -> None:
    """RF-06: the filters are the existing ones; a filtered request does not even ask."""
    teacher, class_id, student = await _setup(session)
    await _compulsory(session, teacher, class_id)

    app = _app(session)
    async with _client(app) as anonymous:
        guest = await anonymous.get(_PAGE, headers=_BROWSER)
    async with _client(app, student) as client:
        sql_statements.clear()
        response = await client.get(path, headers=headers)

    assert response.status_code == 200 and guest.status_code == 200
    assert _MODAL not in guest.text
    assert (_MODAL in response.text) is expected
    asked = any("arena_class_announcement_recipients" in statement.lower() for statement in sql_statements)
    assert asked is expected


@pytest.mark.asyncio
async def test_post_re_render_shows_no_pop_up(session: AsyncSession) -> None:
    """RF-06: a POST that renders a page carries no modal; the next GET restores it."""
    teacher, class_id, _student = await _setup(session)
    judge = await make_user(session, ArenaRole.ARENA_JUDGE)
    own_class = await make_class(session, judge)
    await enroll(session, teacher, class_id, judge)
    await _compulsory(session, teacher, class_id)

    async with _client(_app(session), judge) as client:
        rendered = await client.post(f"/classes/{own_class}/board", data={"title": ""}, headers=_BROWSER)
        page = await client.get(_PAGE, headers=_BROWSER)

    assert rendered.status_code == 200 and "Title is required." in rendered.text
    assert _MODAL not in rendered.text
    assert _MODAL in page.text


@pytest.mark.asyncio
async def test_acknowledge_route_refuses_everything_but_the_callers_own_compulsory_row(
    session: AsyncSession,
) -> None:
    """RF-06: no leak and no change for another user, a common notice or a wrong class."""
    teacher, class_id, student = await _setup(session)
    outsider = await make_user(session)
    other_class = await make_class(session, teacher)
    notice = await _compulsory(session, teacher, class_id)
    common = (await publish(session, teacher, class_id, title="Common")).announcement
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}/acknowledge"

    app = _app(session)
    async with _client(app) as anonymous:
        guest = await anonymous.post(url, data=_ON)
    async with _client(app, outsider) as client:
        foreign = await client.post(url, data=_ON)
    async with _client(app, teacher) as client:
        staff = await client.post(url, data=_ON)
    async with _client(app, student) as client:
        refused = [
            await client.post(f"/classes/{class_id}/board/{common.id}/acknowledge", data=_ON),
            await client.post(f"/classes/{other_class}/board/{notice.id}/acknowledge", data=_ON),
            await client.post(f"/classes/{class_id}/board/missing/acknowledge", data=_ON),
        ]
        read = await client.get(url)

    assert guest.status_code == 401
    assert foreign.status_code == 404 and staff.status_code == 404
    assert [response.status_code for response in refused] == [404, 404, 404]
    assert read.status_code == 405
    rows = await recipients(session, notice.id)
    assert set(rows) == {student.id}
    assert rows[student.id]["acknowledged_at"] is None and rows[student.id]["first_viewed_at"] is None
    assert (await _row(session, common.id, student.id))["acknowledged_at"] is None


@pytest.mark.asyncio
async def test_removed_student_of_a_finished_class_is_prompted_until_acknowledging_and_gains_nothing(
    session: AsyncSession,
) -> None:
    """RF-03/RF-06: pendings survive removal and the end of the class; no board access afterwards."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    class_id = await make_class(
        session, teacher, starts_on=TODAY - timedelta(days=60), finishes_on=TODAY - timedelta(days=1)
    )
    student = await make_user(session)
    await enroll(session, teacher, class_id, student, on=TODAY - timedelta(days=30))
    notice = (await publish(session, teacher, class_id, title="Exam room", required=True)).announcement
    await session.commit()
    detail = f"/classes/{class_id}/board/{notice.id}"

    async with _client(_app(session), student) as client:
        assert (await client.get(detail, headers=_BROWSER)).status_code == 200
        await remove(session, teacher, class_id, student)
        await session.commit()
        viewed = (await _row(session, notice.id, student.id))["first_viewed_at"]
        prompted = [await client.get(path, headers=_BROWSER) for path in (_PAGE, detail)]
        done = await client.post(
            f"{detail}/acknowledge", data=_ON, headers={"Referer": f"http://testserver{detail}?page=1"}
        )
        repeated = await client.post(
            f"{detail}/acknowledge", data=_ON, headers={"Referer": f"http://testserver{_PAGE}"}
        )
        after = await client.get(_PAGE, headers=_BROWSER)
        closed = [await client.get(path, headers=_BROWSER) for path in (detail, f"/classes/{class_id}")]
        view = await client.post(f"{detail}/view")

    assert viewed is not None
    assert all(response.status_code == 200 and "Exam room" in _modal(response) for response in prompted)
    assert done.status_code == 303 and done.headers["location"] == "http://testserver/"
    assert repeated.status_code == 303 and repeated.headers["location"] == _PAGE
    assert _MODAL not in after.text
    assert closed[0].status_code == 404 and view.status_code == 404
    assert "Exam room" not in closed[1].text
    row = await _row(session, notice.id, student.id)
    assert row["first_viewed_at"] == viewed and row["acknowledged_at"] is not None


@pytest.mark.asyncio
async def test_active_student_acknowledging_from_the_notice_page_returns_to_it(session: AsyncSession) -> None:
    """RF-06: only a reader who lost access is diverted to the dashboard."""
    teacher, class_id, student = await _setup(session)
    notice = await _compulsory(session, teacher, class_id)
    detail = f"/classes/{class_id}/board/{notice.id}"

    async with _client(_app(session), student) as client:
        done = await client.post(f"{detail}/acknowledge", data=_ON, headers={"Referer": f"http://testserver{detail}"})
        page = await client.get(detail, headers=_BROWSER)

    assert done.status_code == 303 and done.headers["location"] == detail
    assert page.status_code == 200 and _MODAL not in page.text


@pytest.mark.asyncio
async def test_late_enrolment_is_prompted_and_re_entry_after_acknowledging_is_not(session: AsyncSession) -> None:
    """RF-03: class retroactivity reaches the pop-up; an acknowledgment is never reopened."""
    teacher, class_id, _student = await _setup(session)
    notice = await _compulsory(session, teacher, class_id)
    newcomer = await make_user(session)
    await enroll(session, teacher, class_id, newcomer)
    await session.commit()

    async with _client(_app(session), newcomer) as client:
        prompted = await client.get(_PAGE, headers=_BROWSER)
        await client.post(f"/classes/{class_id}/board/{notice.id}/acknowledge", data=_ON)
        await remove(session, teacher, class_id, newcomer)
        await enroll(session, teacher, class_id, newcomer)
        await session.commit()
        back = await client.get(_PAGE, headers=_BROWSER)

    assert "Exam room" in _modal(prompted)
    assert _MODAL not in back.text


@pytest.mark.asyncio
async def test_tracking_and_student_list_tell_viewing_from_acknowledging(session: AsyncSession) -> None:
    """RF-05/RF-02: after real calls, tracking shows both facts apart and the pending badge clears."""
    teacher, class_id, student = await _setup(session)
    reader = await make_user(session, name="Reader Only")
    admin = await make_user(session, ArenaRole.ARENA_ADMIN, name="Enrolled Admin")
    await enroll(session, teacher, class_id, reader, admin)
    notice = await _compulsory(session, teacher, class_id)
    base = f"/classes/{class_id}/board/{notice.id}"

    app = _app(session)
    async with _client(app, reader) as client:
        assert (await client.post(f"{base}/view")).status_code == 204
    async with _client(app, admin) as client:
        assert (await client.post(f"{base}/view")).status_code == 204
        passive = dict(await _row(session, notice.id, admin.id))
        assert (await client.post(f"{base}/acknowledge", data=_ON)).status_code == 303
    async with _client(app, student) as client:
        before = await client.get(f"/classes/{class_id}?tab=board")
        assert (await client.post(f"{base}/acknowledge", data=_ON)).status_code == 303
        after = await client.get(f"/classes/{class_id}?tab=board")
    async with _client(app, teacher) as client:
        tracking = await client.get(base)

    assert "Confirmation pending" in before.text and "Confirmation pending" not in after.text
    assert passive["first_viewed_at"] is None and passive["acknowledged_at"] is None
    rows = await recipients(session, notice.id)
    assert rows[reader.id]["first_viewed_at"] is not None and rows[reader.id]["acknowledged_at"] is None
    assert rows[student.id]["first_viewed_at"] == rows[student.id]["acknowledged_at"] is not None
    assert rows[admin.id]["first_viewed_at"] == rows[admin.id]["acknowledged_at"] is not None
    assert tracking.status_code == 200
    # The tracking list is two collapsible groups: a recipient who only viewed is still
    # Pending; only an acknowledgment moves a recipient to the Acknowledged group.
    _head, rest = tracking.text.split('id="notice-tracking-pending"', 1)
    pending_group, acknowledged_group = rest.split('id="notice-tracking-success"', 1)
    assert f'id="recipient-{reader.id}"' in pending_group
    assert f'id="recipient-{reader.id}"' not in acknowledged_group
    for acknowledged in (student, admin):
        assert f'id="recipient-{acknowledged.id}"' in acknowledged_group
        assert f'id="recipient-{acknowledged.id}"' not in pending_group


@pytest.mark.asyncio
async def test_publishing_with_the_compulsory_option_prompts_the_students_and_without_it_does_not(
    session: AsyncSession,
) -> None:
    """RF-01/RF-06: the form option is what creates the pending; a common notice never pops up."""
    teacher, class_id, student = await _setup(session)
    form = {"title": "From the form", "body": "Body.", "confirm_permanent": "on"}

    app = _app(session)
    async with _client(app, teacher) as client:
        common = await client.post(f"/classes/{class_id}/board", data=form, follow_redirects=False)
    async with _client(app, student) as client:
        quiet = await client.get(_PAGE, headers=_BROWSER)
    async with _client(app, teacher) as client:
        compulsory = await client.post(
            f"/classes/{class_id}/board", data={**form, "title": "Must read", "required": "on"}, follow_redirects=False
        )
    async with _client(app, student) as client:
        prompted = await client.get(_PAGE, headers=_BROWSER)

    assert common.status_code == 303 and compulsory.status_code == 303
    assert _MODAL not in quiet.text
    assert "Must read" in _modal(prompted) and "1 of" not in _modal(prompted)
