#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-notice tracking, shown on the notice page, and the reading indicators of the two lists (issue #291).

Evidence for RF-05, the indicators of RF-02 and RT-04: totals and rows come from
the materialized recipients, viewing and acknowledging stay apart, removed
students stay identified, later enrolments join earlier notices, only the class
teacher and admins reach the data, and the lists reflect the real rows.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape
from typing import Any

import pytest
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_class_board_tracking_service as tracking_service
from arena.services.arena_class_board_tracking_service import NoticeViewCount
from shared.enumerations import ArenaRole
from tests.arena.class_board_helpers import enroll, make_class, make_user, publish, recipients, remove, stamp
from tests.arena.test_arena_class_manage_routes import _client, _hrefs, _query
from tests.arena.test_arena_classes_routes import _build_app

VIEWED = datetime(2026, 10, 2, 9, 30, tzinfo=UTC)
ACKED = datetime(2026, 10, 3, 18, 45, tzinfo=UTC)


async def _setup(session: AsyncSession) -> tuple[Any, str]:
    """Create a teacher and their class."""
    teacher = await make_user(session, ArenaRole.ARENA_JUDGE, name="Prof. Ada")
    return teacher, await make_class(session, teacher, allow_self_registration=True)


def _totals(response: Response) -> dict[str, int]:
    """Return the totals printed by the tracking section, keyed by their ``data-total``."""
    return {key: int(value) for key, value in re.findall(r'data-total="([a-z-]+)">\s*(\d+)', response.text)}


def _recipient_rows(response: Response) -> list[str]:
    """Return the text of each recipient card, in page order."""
    rows = re.findall(r'<li class="col" id="recipient-[^"]+">(.*?)</li>', response.text, flags=re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", row)).strip() for row in rows]


def _recipient_names(response: Response, state: str) -> list[str]:
    """Return recipient names within one completion group, in display order."""
    group = re.search(
        rf'<details[^>]*aria-labelledby="notice-tracking-{state}"[^>]*>(.*?)</details>',
        response.text,
        flags=re.S,
    )
    assert group is not None
    return [unescape(name) for name in re.findall(r'<span class="d-block fw-semibold">(.*?)</span>', group[1])]


@pytest.mark.asyncio
async def test_tracking_separates_views_acknowledgments_and_removed_students(session: AsyncSession) -> None:
    """RF-05: totals over materialized rows; a late enrolee joins the earlier notice."""
    teacher, class_id = await _setup(session)
    ana, bruno, carla = [await make_user(session, name=name) for name in ("Ana", "bruno", "Carla")]
    await enroll(session, teacher, class_id, ana, bruno, carla)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await stamp(session, notice.id, ana.id, first_viewed_at=VIEWED, acknowledged_at=ACKED)
    await stamp(session, notice.id, bruno.id, first_viewed_at=VIEWED)  # viewed, not acknowledged
    await remove(session, teacher, class_id, bruno)
    dora = await make_user(session, name="Dora")
    await enroll(session, teacher, class_id, dora)  # enrolled after the publication

    totals = await tracking_service.get_tracking_totals(session, announcement_id=notice.id, class_id=class_id)
    rows = await tracking_service.list_recipients(session, announcement_id=notice.id, class_id=class_id)

    assert (totals.recipients, totals.viewed, totals.not_viewed) == (4, 2, 2)
    assert (totals.acknowledged, totals.not_acknowledged) == (1, 3)
    assert (totals.active, totals.removed) == (3, 1)
    # Ordered by name, case-insensitively.
    assert [(row.name, row.is_active) for row in rows] == [
        ("Ana", True),
        ("bruno", False),
        ("Carla", True),
        ("Dora", True),
    ]
    by_name = {row.name: row for row in rows}
    assert by_name["bruno"].first_viewed_at is not None and by_name["bruno"].acknowledged_at is None
    assert by_name["Dora"].first_viewed_at is None and by_name["Dora"].acknowledged_at is None
    assert len(rows) == 4


@pytest.mark.asyncio
async def test_tracking_shows_all_recipients_in_sorted_groups_without_pagination(session: AsyncSession) -> None:
    """All recipients appear, grouped by view state and ordered by name."""
    teacher, class_id = await _setup(session)
    students = [await make_user(session, name=f"Student {index:02d}") for index in range(27)]
    await enroll(session, teacher, class_id, *students)
    notice = (await publish(session, teacher, class_id)).announcement
    for student in students[:26]:
        await stamp(session, notice.id, student.id, first_viewed_at=VIEWED)
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"

    app = _build_app(session)
    async with _client(app, teacher) as client:
        first = await client.get(f"{url}?origin=manage&page=2&back_page=3")
        second = await client.get(f"{url}?origin=manage&recipients_page=2&page=2&back_page=3")
        past_the_end = await client.get(f"{url}?recipients_page=99")

    for response in (first, second, past_the_end):
        assert len(_recipient_rows(response)) == 27
        assert _recipient_names(response, "success") == [student.nome for student in students[:26]]
        assert _recipient_names(response, "pending") == [students[26].nome]
        assert "Recipients pagination" not in response.text
        assert not _hrefs(response, r"recipients_page=")
        assert _totals(response) == {"recipients": 27, "active": 27, "removed": 0, "viewed": 26, "not-viewed": 1}
    # A common notice shows no acknowledgment figures or column.
    assert "Acknowledged" not in first.text
    back = _hrefs(first, rf"#notice-{notice.id}$")
    assert len(back) == 1
    assert _query(back[0].split("#")[0]) == {"tab": "board", "page": "2", "back_page": "3"}


@pytest.mark.asyncio
async def test_notice_page_tracks_each_recipient_below_the_body(session: AsyncSession) -> None:
    """RF-05: the section distinguishes viewed from acknowledged and active from removed."""
    teacher, class_id = await _setup(session)
    ana, bruno = await make_user(session, name="Ana"), await make_user(session, name="Bruno")
    aaron = await make_user(session, name="aaron")
    await enroll(session, teacher, class_id, ana, bruno, aaron)
    notice = (await publish(session, teacher, class_id, title="Exam", body="Secret body", required=True)).announcement
    empty = (await publish(session, await make_user(session, ArenaRole.ARENA_ADMIN), class_id)).announcement
    await stamp(session, notice.id, ana.id, first_viewed_at=VIEWED, acknowledged_at=ACKED)
    await stamp(session, notice.id, aaron.id, first_viewed_at=VIEWED)
    await remove(session, teacher, class_id, bruno)
    await session.commit()

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/board/{notice.id}")
        before = await recipients(session, notice.id)
        again = await client.get(f"/classes/{class_id}/board/{notice.id}")

    # The tracking comes after the body on the same page.
    assert response.status_code == 200 and "Secret body" in response.text
    assert response.text.index("Secret body") < response.text.index('id="notice-tracking"')
    assert _totals(response) == {
        "recipients": 3,
        "active": 2,
        "removed": 1,
        "viewed": 2,
        "not-viewed": 1,
        "acknowledged": 1,
        "not-acknowledged": 2,
    }
    assert _recipient_names(response, "success") == ["Ana"]
    assert _recipient_names(response, "pending") == ["aaron", "Bruno"]
    assert _recipient_rows(response) == [
        f"aaron {aaron.email_normalizado}",
        f"Bruno {bruno.email_normalizado}",
        f"Ana {ana.email_normalizado}",
    ]
    groups = re.findall(r'<details[^>]*aria-labelledby="notice-tracking-(pending|success)"([^>]*)>', response.text)
    assert [state for state, _ in groups] == ["pending", "success"]
    assert "open" in groups[0][1] and "open" not in groups[1][1]
    tooltips = [unescape(title) for title in re.findall(r'title="(Membership: .*?)"', response.text, flags=re.S)]
    assert len(tooltips) == 3
    assert tooltips[0] == "Membership: Active"
    assert tooltips[1] == "Membership: Removed"
    assert tooltips[2] == "Membership: Active\nSeen at 2026-10-03 18:45 UTC"
    # Opening the page as the teacher records nothing.
    assert again.status_code == 200 and await recipients(session, notice.id) == before
    assert len(await recipients(session, empty.id)) == 3


@pytest.mark.asyncio
async def test_notice_without_recipients_shows_an_empty_state(session: AsyncSession) -> None:
    """RF-05: a class without students still has a tracking section."""
    teacher, class_id = await _setup(session)
    notice = (await publish(session, teacher, class_id)).announcement
    await session.commit()

    app = _build_app(session)
    async with _client(app, teacher) as client:
        response = await client.get(f"/classes/{class_id}/board/{notice.id}")
        manage = await client.get(f"/classes/{class_id}/manage?tab=board")

    assert "No recipients" in response.text and _recipient_rows(response) == []
    assert _totals(response) == {"recipients": 0, "active": 0, "removed": 0, "viewed": 0, "not-viewed": 0}
    assert ">0 / 0</a>" in manage.text
    assert await tracking_service.count_views_for_announcements(session, [notice.id, "unknown"]) == {
        notice.id: NoticeViewCount(),
        "unknown": NoticeViewCount(),
    }
    assert await tracking_service.count_views_for_announcements(session, []) == {}


@pytest.mark.asyncio
async def test_only_the_class_teacher_and_admins_get_the_tracking_section(session: AsyncSession) -> None:
    """RF-05/RT-04: the section is neither rendered nor leaked to anybody else, by direct URL either."""
    teacher, class_id = await _setup(session)
    other_class = await make_class(session, teacher)
    student, removed, outsider = await make_user(session), await make_user(session), await make_user(session)
    enrolled_judge = await make_user(session, ArenaRole.ARENA_JUDGE)
    other_teacher = await make_user(session, ArenaRole.ARENA_JUDGE)
    await make_class(session, other_teacher)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    await enroll(session, teacher, class_id, student, removed, enrolled_judge)
    notice = (await publish(session, teacher, class_id, required=True)).announcement
    await remove(session, teacher, class_id, removed)
    await session.commit()
    url = f"/classes/{class_id}/board/{notice.id}"
    missing = "00000000-0000-0000-0000-000000000000"

    app = _build_app(session)
    seen: dict[str, tuple[int, bool]] = {}
    for label, user in {
        "student": student,
        "removed": removed,
        "outsider": outsider,
        "enrolled judge": enrolled_judge,
        "other teacher": other_teacher,
        "teacher": teacher,
        "admin": admin,
    }.items():
        async with _client(app, user) as client:
            response = await client.get(url)
        seen[label] = (response.status_code, 'id="notice-tracking"' in response.text)
        if label not in {"teacher", "admin"}:
            for private in (student.email_normalizado, removed.email_normalizado, 'aria-label="Pending recipients"'):
                assert private not in response.text  # no recipient data, with or without the notice
    async with _client(app) as client:
        guest = await client.get(url, follow_redirects=False)
    async with _client(app, teacher) as client:
        wrong = [
            (await client.get(f"/classes/{other_class}/board/{notice.id}")).status_code,
            (await client.get(f"/classes/{class_id}/board/{missing}")).status_code,
            (await client.get(f"/classes/{missing}/board/{notice.id}")).status_code,
            (await client.get(f"{url}/tracking")).status_code,  # the separate page is gone
        ]

    assert seen == {
        "student": (200, False),
        "removed": (200, False),
        "outsider": (404, False),
        "enrolled judge": (200, False),
        "other teacher": (404, False),
        "teacher": (200, True),
        "admin": (200, True),
    }
    assert guest.status_code == 303 and "/auth/login" in guest.headers["location"]
    assert wrong == [404, 404, 404, 404]


@pytest.mark.asyncio
async def test_management_list_links_each_notice_to_its_tracking_section_with_real_counts(
    session: AsyncSession,
) -> None:
    """RF-05/RF-02: the management view shows how many recipients viewed each notice."""
    teacher, class_id = await _setup(session)
    first, second = await make_user(session), await make_user(session)
    await enroll(session, teacher, class_id, first, second)
    notice = (await publish(session, teacher, class_id, title="Exam room")).announcement
    await stamp(session, notice.id, first.id, first_viewed_at=VIEWED)
    await session.commit()

    app = _build_app(session)
    async with _client(app, teacher) as client:
        manage = await client.get(f"/classes/{class_id}/manage?tab=board&page=1&back_page=3")
        detail = await client.get(f"/classes/{class_id}/board/{notice.id}?origin=manage&back_page=3")
        as_reader = await client.get(f"/classes/{class_id}/board/{notice.id}")

    links = _hrefs(manage, r"#notice-tracking")
    assert len(links) == 1 and f"/classes/{class_id}/board/{notice.id}?" in links[0]
    assert _query(links[0].split("#")[0]) == {"origin": "manage", "back_page": "3"}
    assert ">1 / 2</a>" in manage.text
    # Whoever manages the class gets the section whatever page they opened the notice from.
    assert 'id="notice-tracking"' in detail.text and 'id="notice-tracking"' in as_reader.text
    assert not _hrefs(detail, r"/tracking$")
    # Showing the counts did not count the teacher or touch the rows.
    rows = await recipients(session, notice.id)
    assert rows[second.id]["first_viewed_at"] is None and teacher.id not in rows


@pytest.mark.asyncio
async def test_student_list_marks_the_readers_own_state_and_hides_management(session: AsyncSession) -> None:
    """RF-02/RT-04: per-reader indicators from the real rows; nothing of the tracking leaks."""
    teacher, class_id = await _setup(session)
    student, classmate = await make_user(session), await make_user(session)
    admin = await make_user(session, ArenaRole.ARENA_ADMIN)
    await enroll(session, teacher, class_id, student, classmate, admin)
    read = (await publish(session, teacher, class_id, title="Read common")).announcement
    await publish(session, teacher, class_id, title="Unread common")
    seen = (await publish(session, teacher, class_id, title="Seen compulsory", required=True)).announcement
    done = (await publish(session, teacher, class_id, title="Done compulsory", required=True)).announcement
    await stamp(session, read.id, student.id, first_viewed_at=VIEWED)
    await stamp(session, seen.id, student.id, first_viewed_at=VIEWED)
    await stamp(session, done.id, student.id, first_viewed_at=VIEWED, acknowledged_at=ACKED)
    # The classmate's state must not show through.
    await stamp(session, done.id, classmate.id, first_viewed_at=None, acknowledged_at=None)
    await session.commit()

    app = _build_app(session)
    pages: dict[str, Response] = {}
    for label, user in {"student": student, "classmate": classmate, "teacher": teacher, "admin": admin}.items():
        async with _client(app, user) as client:
            pages[label] = await client.get(f"/classes/{class_id}")

    def badges(response: Response) -> dict[str, list[str]]:
        cells = re.findall(r'<td class="arena-class-board-title"[^>]*>(.*?)</td>', response.text, flags=re.S)
        return {
            re.search(r"<a [^>]*>([^<]+)</a>", cell).group(1): re.findall(
                r'<span class="badge[^"]*">([^<]+)</span>', cell
            )  # type: ignore[union-attr]
            for cell in cells
        }

    assert badges(pages["student"]) == {
        "Done compulsory": ["Required"],
        "Seen compulsory": ["Required", "Confirmation pending"],
        "Unread common": ["New"],
        "Read common": [],
    }
    assert badges(pages["classmate"])["Done compulsory"] == ["Required", "New", "Confirmation pending"]
    # Staff are never recorded, so they get no reading state -- even the enrolled admin.
    for staff in ("teacher", "admin"):
        assert all(labels in ([], ["Required"]) for labels in badges(pages[staff]).values())
    for response in pages.values():
        assert "/tracking" not in response.text and "Viewed</th>" not in response.text
        assert "Add new notice" not in response.text
    # Rendering the indicators wrote nothing.
    assert (await recipients(session, seen.id))[classmate.id]["first_viewed_at"] is None
