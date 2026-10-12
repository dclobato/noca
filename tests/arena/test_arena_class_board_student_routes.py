#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reading side of the class notice board: student tab and the notice page (issue #290).

Evidence for RF-02 and RT-04: the board is read in the student tab without any
management control, the notice page validates the class/notice association and
the reader by direct URL, a removed student reaches only a compulsory notice
still unacknowledged, and listing the board records nothing. What opening a
notice records is covered by ``test_arena_class_board_view_routes.py`` (#291).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_board_query_service
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients, remove, stamp
from tests.arena.test_arena_class_manage_routes import _client, _hrefs, _query
from tests.arena.test_arena_classes_routes import _build_app

BOARD_NOTE = "Register for this class to see its notice board."
BACK = "Back to notice board"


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
@pytest.mark.parametrize("viewer_role", [ArenaRole.ARENA_USER, ArenaRole.ARENA_JUDGE, ArenaRole.ARENA_ADMIN])
async def test_student_tab_lists_the_board_read_only_for_every_viewer(
    session: AsyncSession, viewer_role: ArenaRole
) -> None:
    teacher, class_id, student = await _setup(session)
    older = (await publish(session, teacher, class_id, title="Older notice")).announcement
    newer = (await publish(session, teacher, class_id, title="Newer notice", required=True)).announcement
    viewers = {ArenaRole.ARENA_USER: student, ArenaRole.ARENA_JUDGE: teacher}
    viewer = viewers.get(viewer_role) or await make_user(session, ArenaRole.ARENA_ADMIN)
    await session.commit()

    app = _build_app(session)
    async with _client(app, viewer) as client:
        response = await client.get(f"/classes/{class_id}")

    assert response.status_code == 200
    assert response.text.index("Newer notice") < response.text.index("Older notice")
    assert "Body of the notice." not in response.text
    assert response.text.count("Required</span>") == 1
    rows = _hrefs(response, rf"/classes/{class_id}/board/")
    assert [url.split("/board/")[1] for url in rows[::2]] == [newer.id, older.id]  # no origin, no page
    assert "row-href.js" in response.text and "highlight-row.js" in response.text
    # No management control on the student page, whoever is looking.
    for control in ("/board/new", "Add new notice", f"/classes/{class_id}/manage", "origin=manage"):
        assert control not in response.text
    # Listing a notice records nothing.
    assert (await recipients(session, newer.id))[student.id]["first_viewed_at"] is None


@pytest.mark.asyncio
async def test_student_tab_empty_state_and_pagination(session: AsyncSession) -> None:
    teacher, class_id, student = await _setup(session)

    app = _build_app(session)
    async with _client(app, student) as client:
        empty = await client.get(f"/classes/{class_id}")
    assert "No notices yet" in empty.text

    for index in range(26):
        await publish(session, teacher, class_id, title=f"Notice {index:02d}")
    await session.commit()
    async with _client(app, student) as client:
        first = await client.get(f"/classes/{class_id}")
        second = await client.get(f"/classes/{class_id}?page=2")

    assert first.text.count('class="arena-clickable-row"') == 25
    assert second.text.count('class="arena-clickable-row"') == 1 and "Notice 00" in second.text
    assert _hrefs(first, rf"/classes/{class_id}\?page=2$")
    assert [_query(url) for url in _hrefs(second, rf"/classes/{class_id}/board/")] == [{"page": "2"}] * 2


@pytest.mark.asyncio
async def test_prospective_student_gets_the_access_note_without_any_query(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    teacher, class_id, _student = await _setup(session, allow_self_registration=True)
    await publish(session, teacher, class_id, title="Members only")
    visitor = await make_user(session)
    await session.commit()
    _forbid_board_query(monkeypatch)

    app = _build_app(session)
    async with _client(app, visitor) as client:
        response = await client.get(f"/classes/{class_id}")

    assert response.status_code == 200
    assert BOARD_NOTE in response.text
    assert "Members only" not in response.text and "/board/" not in response.text


@pytest.mark.asyncio
async def test_problem_sets_tab_never_queries_the_board(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    teacher, class_id, student = await _setup(session)
    await publish(session, teacher, class_id, title="Not on this tab")
    await session.commit()
    _forbid_board_query(monkeypatch)

    app = _build_app(session)
    async with _client(app, student) as client:
        response = await client.get(f"/classes/{class_id}?tab=problem-sets")

    assert response.status_code == 200 and "Not on this tab" not in response.text


@pytest.mark.asyncio
async def test_notice_page_shows_the_notice_and_returns_to_the_tab_of_origin(session: AsyncSession) -> None:
    teacher, class_id, student = await _setup(session)
    notice = (await publish(session, teacher, class_id, title="Exam room", body="Bring ID & **pen**")).announcement
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"
    student_board = f"http://testserver/classes/{class_id}"

    app = _build_app(session)
    async with _client(app, student) as client:
        plain = await client.get(url)
        paged = await client.get(f"{url}?page=3")
        forged = await client.get(f"{url}?origin=manage&page=2&back_page=5")
    async with _client(app, teacher) as client:
        managed = await client.get(f"{url}?origin=manage&page=2&back_page=5")
        as_reader = await client.get(url)

    assert plain.status_code == 200
    for expected in ("Exam room", "Prof. Ada", "Published by", 'class="noca-markdown"'):
        assert expected in plain.text
    # The Markdown source reaches the page entity-escaped, inside a non-executable blob.
    assert 'type="text/plain">Bring ID &amp; **pen**</script>' in plain.text
    assert _hrefs(plain, r"#notice-") == [f"{student_board}#notice-{notice.id}"]
    assert _hrefs(paged, r"#notice-") == [f"{student_board}?page=3#notice-{notice.id}"]
    # ``origin=manage`` is honoured for whoever manages the class and for nobody else.
    assert _hrefs(forged, r"#notice-") == [f"{student_board}?page=2#notice-{notice.id}"]
    back = _hrefs(managed, r"#notice-")
    assert len(back) == 1 and back[0].startswith(f"{student_board}/manage?")
    assert _query(back[0].split("#")[0]) == {"tab": "board", "page": "2", "back_page": "5"}
    assert _hrefs(as_reader, r"#notice-") == [f"{student_board}#notice-{notice.id}"]
    # Opening the notice recorded the student's first view (RF-04); the teacher has no row.
    rows = await recipients(session, notice.id)
    assert rows[student.id]["first_viewed_at"] is not None and teacher.id not in rows


@pytest.mark.asyncio
async def test_notice_page_refuses_wrong_class_strangers_and_guests(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session, allow_self_registration=True)
    other_class = await make_class(session, teacher)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    outsider = await make_user(session)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"

    app = _build_app(session)
    async with _client(app, teacher) as client:
        assert (await client.get(f"/classes/{other_class}/board/{notice.id}")).status_code == 404
        assert (await client.get(f"/classes/{class_id}/board/00000000-0000-0000-0000-000000000000")).status_code == 404
        assert (await client.get(f"/classes/00000000-0000-0000-0000-000000000000/board/{notice.id}")).status_code == 404
    for stranger in (outsider, other_teacher):
        async with _client(app, stranger) as client:
            response = await client.get(url)
        # The same answer as for a notice that does not exist: nothing confirms it is there.
        assert (response.status_code, response.json()) == (404, {"detail": "Notice not found"})
    async with _client(app) as client:
        guest = await client.get(url, follow_redirects=False)
    assert guest.status_code == 303 and "/auth/login" in guest.headers["location"]


@pytest.mark.asyncio
async def test_removed_student_reaches_only_unacknowledged_compulsory_notices(session: AsyncSession) -> None:
    teacher, class_id, student = await _setup(session, allow_self_registration=True)
    common = (await publish(session, teacher, class_id, title="Common notice")).announcement
    required = (await publish(session, teacher, class_id, title="Compulsory notice", required=True)).announcement
    await remove(session, teacher, class_id, student)
    later = (await publish(session, teacher, class_id, title="After removal", required=True)).announcement
    await session.commit()
    base = f"/classes/{class_id}/board"

    app = _build_app(session)
    async with _client(app, student) as client:
        board = await client.get(f"/classes/{class_id}")
        pending = await client.get(f"{base}/{required.id}?origin=manage&page=2")
        statuses = {notice.title: (await client.get(f"{base}/{notice.id}")).status_code for notice in (common, later)}

    # Never the general list.
    assert BOARD_NOTE in board.text and "Compulsory notice" not in board.text
    assert pending.status_code == 200 and "Compulsory notice" in pending.text
    assert BACK not in pending.text and "#notice-" not in pending.text  # no way back to the board
    assert statuses == {"Common notice": 404, "After removal": 404}

    # Already viewed, still unacknowledged: the exception stands.
    await stamp(session, required.id, student.id, first_viewed_at=datetime.now(UTC))
    await session.commit()
    async with _client(app, student) as client:
        assert (await client.get(f"{base}/{required.id}")).status_code == 200

    # Acknowledged: the exception ends.
    await stamp(session, required.id, student.id, acknowledged_at=datetime.now(UTC))
    await session.commit()
    async with _client(app, student) as client:
        assert (await client.get(f"{base}/{required.id}")).status_code == 404


@pytest.mark.asyncio
async def test_new_member_reads_notices_published_before_enrolment(session: AsyncSession) -> None:
    teacher, class_id, _student = await _setup(session)
    notice = (await publish(session, teacher, class_id, title="Before you joined")).announcement
    newcomer = await make_user(session)
    await enroll(session, teacher, class_id, newcomer)
    await session.commit()

    app = _build_app(session)
    async with _client(app, newcomer) as client:
        board = await client.get(f"/classes/{class_id}")
        detail = await client.get(f"/classes/{class_id}/board/{notice.id}")

    assert "Before you joined" in board.text and detail.status_code == 200
