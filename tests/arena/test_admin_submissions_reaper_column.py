#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reaper requeue column of the Arena admin submission list (#348)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import admin_submission_service
from arena.services.pagination_service import PaginationParams
from arena.services.submission_list_service import build_arena_submission_query, get_user_submissions
from shared.db_schema.arena.arena_submissions import arena_submission_judgments
from shared.services.judge_diagnostics_model import ReaperRequeueSummary
from tests.arena.test_admin_submissions_route import (
    _build_app,
    _insert_submission,
    _make_language,
    _make_problem,
    _make_user,
)
from tests.interactive_diagnostics_seeds import insert_dispatch

pytestmark = pytest.mark.asyncio

OWNER = "arena_judgment_id"
FOOTER = "nor the operational retries of judgments held after infrastructure failures"
_TEMPLATE_ROOT = Path(__file__).resolve().parents[2]


async def _submission(
    session: AsyncSession,
    user_id: str,
    problem_id: str,
    language_id: str,
    *,
    status: str = "DONE",
    verdict: str | None = "AC",
    minutes_ago: int = 0,
) -> tuple[str, str]:
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    submission_id = await _insert_submission(session, user_id, problem_id, language_id, created_at=created)
    judgment_id = str(uuid.uuid4())
    await session.execute(
        insert(arena_submission_judgments).values(
            id=judgment_id,
            submission_id=submission_id,
            status=status,
            final_verdict=verdict,
            autojudge_verdict=verdict,
            created_at=created,
        )
    )
    return submission_id, judgment_id


async def _seed(session: AsyncSession) -> dict[str, str]:
    """Seed four submissions: never requeued, requeued twice, still running, and without history."""
    user = await _make_user(session)
    language = await _make_language(session)
    problem = await _make_problem(session, user.id)
    ids: dict[str, str] = {}
    _sub, ids["zero"] = await _submission(session, user.id, problem.id, language.id, minutes_ago=4)
    await insert_dispatch(session, owner_column=OWNER, owner_id=ids["zero"], state="completed", judge_mode="standard")
    _sub, ids["twice"] = await _submission(session, user.id, problem.id, language.id, verdict="WA", minutes_ago=3)
    for count, state in ((0, "abandoned"), (1, "abandoned"), (2, "completed")):
        await insert_dispatch(
            session,
            owner_column=OWNER,
            owner_id=ids["twice"],
            state=state,
            requeue_count=count,
            started_offset_s=100 * count,
            duration_s=None if state == "abandoned" else 10.0,
        )
    _sub, ids["running"] = await _submission(
        session, user.id, problem.id, language.id, status="JUDGING", verdict=None, minutes_ago=2
    )
    await insert_dispatch(
        session, owner_column=OWNER, owner_id=ids["running"], state="active", requeue_count=1, duration_s=None
    )
    _sub, ids["legacy"] = await _submission(session, user.id, problem.id, language.id, minutes_ago=1)
    await session.commit()
    return ids


def _cells(html: str) -> list[str]:
    """Return the text of each row's reaper cell, newest submission first."""
    cells = re.findall(r'<td class="text-center text-nowrap">(.*?)</td>', html, flags=re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip() for cell in cells]


async def test_the_service_attaches_one_summary_per_row(session: AsyncSession) -> None:
    ids = await _seed(session)

    page = await admin_submission_service.list_submissions_paginated(session, page=1, per_page=25)

    by_judgment = {row.judgment_id: row.reaper_requeues for row in page.items}
    assert by_judgment == {
        ids["zero"]: ReaperRequeueSummary(0, False),
        ids["twice"]: ReaperRequeueSummary(2, False),
        ids["running"]: ReaperRequeueSummary(1, True),
        ids["legacy"]: ReaperRequeueSummary(None, False),
    }


async def test_a_submission_without_a_judgment_is_not_available(session: AsyncSession) -> None:
    user = await _make_user(session)
    language = await _make_language(session)
    problem = await _make_problem(session, user.id)
    await _insert_submission(session, user.id, problem.id, language.id)
    await session.commit()

    page = await admin_submission_service.list_submissions_paginated(session, page=1, per_page=25)

    (row,) = page.items
    assert row.judgment_id is None
    assert row.reaper_requeues == ReaperRequeueSummary(None, False)


async def test_the_admin_page_shows_the_column_values_and_footer(session: AsyncSession) -> None:
    await _seed(session)
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/submissions")

    assert response.status_code == 200, response.text
    assert ">Reaper</span>" in response.text
    assert FOOTER in response.text
    assert _cells(response.text) == ["Not available", "1 provisional", "2", "0"]
    assert 'class="badge text-bg-warning"' in response.text


async def test_filters_pagination_and_sorting_still_apply(session: AsyncSession) -> None:
    await _seed(session)
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        by_verdict = await client.get("/admin/dashboard/submissions", params={"verdict_filter": "WA"})
        by_status = await client.get("/admin/dashboard/submissions", params={"status_filter": "JUDGING"})
        oldest = await client.get("/admin/dashboard/submissions", params={"sort_dir": "asc"})
        second_page = await client.get("/admin/dashboard/submissions", params={"per_page": "10", "page": "2"})

    assert _cells(by_verdict.text) == ["2"]
    assert _cells(by_status.text) == ["1 provisional"]
    assert _cells(oldest.text) == ["0", "2", "1 provisional", "Not available"]
    assert second_page.status_code == 200
    assert _cells(second_page.text) == ["Not available", "1 provisional", "2", "0"]


async def test_an_empty_list_spans_the_new_column(session: AsyncSession) -> None:
    app = _build_app(session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/submissions")

    assert '<td colspan="7" class="text-center text-muted py-3">No submissions found.</td>' in response.text


async def test_a_non_admin_gets_neither_the_page_nor_the_column(session: AsyncSession) -> None:
    await _seed(session)
    app = _build_app(session, authorized=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/dashboard/submissions")

    assert response.status_code == 403
    assert FOOTER not in response.text


async def test_participant_lists_never_carry_the_count(session: AsyncSession) -> None:
    """The user's own list and status JSON use the base query, which has no judgment id or count."""
    ids = await _seed(session)
    user_id = (await admin_submission_service.list_submissions_paginated(session, page=1, per_page=25)).items[0].user_id

    own = await get_user_submissions(session=session, user_id=user_id, params=PaginationParams(page=1, per_page=25))

    assert len(own.items) == len(ids)
    assert not any(hasattr(row, "reaper_requeues") for row in own.items)
    assert "active_judgment_id" not in build_arena_submission_query(user_id=user_id).selected_columns
    participant_templates = [
        path
        for module in ("arena", "web")
        for path in (_TEMPLATE_ROOT / module / "template").rglob("*.html")
        if "judge_requeue_macros" in path.read_text(encoding="utf-8")
    ]
    assert sorted(path.relative_to(_TEMPLATE_ROOT).as_posix() for path in participant_templates) == [
        "arena/template/admin/dashboard_submissions.html",
        "web/template/contest/submissions_list.html",
    ]
