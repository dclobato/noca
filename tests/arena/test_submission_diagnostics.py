#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Interactive diagnostics on the Arena submission detail page (#340)."""

from __future__ import annotations

import re
import uuid

import pytest
from _tc_helpers import make_arena_test_case
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from shared.db_schema import arena_submission_interactive_attempts, arena_submission_judgments
from shared.enumerations import ArenaRole, ProblemValidatorType, Verdict
from tests.arena.test_arena_submission_routes import (
    _build_app,
    _login_user,
    _make_arena_user,
    _make_language,
    _make_submission_with_judgment,
)
from tests.interactive_diagnostics_seeds import insert_cases, insert_dispatch

pytestmark = pytest.mark.asyncio

OWNER = "arena_judgment_id"


async def _interactive_problem(
    session: AsyncSession,
    author: ArenaUser,
    *,
    cases: int,
    validator_type: ProblemValidatorType = ProblemValidatorType.INTERACTIVE,
) -> ArenaProblem:
    problem = ArenaProblem(
        arena_number=int(uuid.uuid4().int % 100_000) + 1,
        title="Find the Box",
        owner_id=author.id,
        problem_statement="<p>Guess.</p>",
        enabled=True,
        validator_type=validator_type,
    )
    session.add(problem)
    await session.flush()
    for ordinal in range(1, cases + 1):
        session.add(make_arena_test_case(problem.id, ordinal))
    await session.commit()
    await session.refresh(problem)
    return problem


async def _recovered(
    session: AsyncSession, *, status: str = "DONE", verdict: str | None = "AC", cases: int = 3
) -> tuple[str, str, str, str, ArenaUser]:
    """Seed an interactive Arena judgment with an abandoned and a completed dispatch."""
    author = await _make_arena_user(session, email_prefix="author")
    owner = await _make_arena_user(session, email_prefix="owner")
    problem = await _interactive_problem(session, author, cases=cases)
    language = await _make_language(session)
    submission_id, judgment_id = await _make_submission_with_judgment(
        session, owner, problem, language, verdict=verdict, status=status
    )
    first = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="abandoned", end_reason="superseded", duration_s=None
    )
    await insert_cases(session, first, [(1, 1, Verdict.AC)])
    second = await insert_dispatch(
        session,
        owner_column=OWNER,
        owner_id=judgment_id,
        state="completed",
        end_reason="verdict",
        started_offset_s=100,
        duration_s=98.583,
        queued_at_source="reaper_requeue",
        requeue_count=1,
        current=True,
    )
    await insert_cases(session, second, [(ordinal, 1, Verdict.AC) for ordinal in range(1, cases + 1)])
    await session.commit()
    return submission_id, judgment_id, first, second, owner


async def _get(app: FastAPI, user: ArenaUser | None, *paths: str) -> list[Response]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if user is not None:
            _login_user(client, app, user)
        return [await client.get(path) for path in paths]


@pytest.mark.parametrize(("status", "verdict"), [("DONE", "AC"), ("DONE", "WA"), ("DONE", "TLE"), ("FAILED", None)])
async def test_admins_see_the_history_after_any_outcome(
    session: AsyncSession, status: str, verdict: str | None
) -> None:
    submission_id, _judgment, _first, second, _owner = await _recovered(session, status=status, verdict=verdict)
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    app = _build_app(session)

    page, summary, cases = await _get(
        app,
        admin,
        f"/submissions/{submission_id}",
        f"/submissions/{submission_id}/diagnostics/summary",
        f"/submissions/{submission_id}/diagnostics/dispatches/{second}/cases",
    )

    assert page.status_code == 200, page.text
    text = page.text
    assert "Judgment diagnostics" in text
    assert re.search(r'<details\s+class="noca-form-disclosure arena-judgment-diagnostics">\s*<summary>', text)
    assert re.search(r'<summary>\s*Judgment diagnostics.*?</summary>\s*<div id="judge-diagnostics"', text, re.S)
    assert "Dispatch 2" in text and "Dispatch 1" in text
    assert "98.583 s" in text
    assert "Unknown — the end was never observed" in text
    assert "htmx.min.js" in text
    assert summary.status_code == 200 and "Judgment diagnostics" in summary.text
    assert "arena-judgment-diagnostics" not in summary.text
    assert cases.status_code == 200 and "Case duration (ms)" in cases.text


async def test_timestamps_name_the_viewer_time_zone(session: AsyncSession) -> None:
    submission_id, _judgment, _first, _second, _owner = await _recovered(session)
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    app = _build_app(session)

    (summary,) = await _get(app, admin, f"/submissions/{submission_id}/diagnostics/summary")

    # Every timestamp is formatted in the viewer's zone, with the zone named.
    stamps = re.findall(r"2026-10-2\d \d{2}:\d{2}:\d{2} ([^\s<]+)", summary.text)
    assert stamps
    assert all(re.fullmatch(r"[A-Z]{2,5}|[+-]\d{2,4}", zone) for zone in stamps)
    assert "98.583 s" in summary.text
    # This seeded judgment has no slowest-case wall time: it reads "Not available", not 0 ms.
    assert "0 ms" not in summary.text


async def test_owners_teachers_and_guests_never_get_the_history(session: AsyncSession) -> None:
    submission_id, _judgment, _first, second, owner = await _recovered(session, verdict="WA")
    teacher = await _make_arena_user(session, role=ArenaRole.ARENA_JUDGE, email_prefix="teacher")
    app = _build_app(session)
    summary_path = f"/submissions/{submission_id}/diagnostics/summary"
    cases_path = f"/submissions/{submission_id}/diagnostics/dispatches/{second}/cases"

    owner_page, owner_summary, owner_cases = await _get(
        app, owner, f"/submissions/{submission_id}", summary_path, cases_path
    )
    teacher_summary, teacher_cases = await _get(app, teacher, summary_path, cases_path)
    guest_summary, guest_cases = await _get(app, None, summary_path, cases_path)

    assert owner_page.status_code == 200
    assert "Judgment diagnostics" not in owner_page.text
    statuses = [
        response.status_code
        for response in (owner_summary, owner_cases, teacher_summary, teacher_cases, guest_summary, guest_cases)
    ]
    assert statuses == [403, 403, 403, 403, 401, 401]


async def test_a_dispatch_of_another_or_superseded_judgment_is_not_found(session: AsyncSession) -> None:
    submission_id, judgment_id, _first, second, _owner = await _recovered(session)
    other_submission, _other_judgment, _o1, other_dispatch, _o = await _recovered(session)
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    await session.execute(
        update(arena_submission_judgments)
        .where(arena_submission_judgments.c.id == judgment_id)
        .values(status="SUPERSEDED")
    )
    await session.execute(
        insert(arena_submission_judgments).values(id=str(uuid.uuid4()), submission_id=submission_id, status="QUEUED")
    )
    await session.commit()
    app = _build_app(session)

    foreign, stale, own = await _get(
        app,
        admin,
        f"/submissions/{other_submission}/diagnostics/dispatches/{second}/cases",
        f"/submissions/{submission_id}/diagnostics/dispatches/{second}/cases",
        f"/submissions/{other_submission}/diagnostics/dispatches/{other_dispatch}/cases",
    )

    assert [r.status_code for r in (foreign, stale, own)] == [404, 404, 200]


async def test_a_legacy_judgment_and_its_retained_conversation(session: AsyncSession) -> None:
    author = await _make_arena_user(session, email_prefix="author")
    owner = await _make_arena_user(session, email_prefix="owner")
    problem = await _interactive_problem(session, author, cases=3)
    language = await _make_language(session)
    submission_id, judgment_id = await _make_submission_with_judgment(session, owner, problem, language, verdict="WA")
    await session.execute(
        insert(arena_submission_interactive_attempts).values(
            id=str(uuid.uuid4()),
            judgment_id=judgment_id,
            attempt_number=1,
            test_case_ordinal=3,
            transcript={"lines": [{"dir": "user", "line": "? 1"}], "truncated": True},
        )
    )
    await session.commit()
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    app = _build_app(session)

    (page,) = await _get(app, admin, f"/submissions/{submission_id}")

    text = page.text
    assert "Diagnostics history is not available for this judgment" in text
    assert "keeps the conversation of one case only" in text
    assert "case 3" in text
    assert "The stored conversation is truncated." in text
    assert "It is shown below." in text


async def test_the_case_pager_swaps_only_the_panel(session: AsyncSession) -> None:
    submission_id, _judgment, _first, second, _owner = await _recovered(session, cases=60)
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    app = _build_app(session)
    path = f"/submissions/{submission_id}/diagnostics/dispatches/{second}/cases"

    first_page, second_page = await _get(app, admin, path, f"{path}?page=2")

    assert "Case attempts 1–50 of 60" in first_page.text
    assert f'hx-get="http://test{path}?page=2"' in first_page.text
    assert f'hx-target="#diagnostics-cases-{second}"' in first_page.text
    assert "Case attempts 51–60 of 60" in second_page.text


# ---------------------------------------------------------------------------
# Standard judge (#347)
# ---------------------------------------------------------------------------


async def _standard(session: AsyncSession, *, status: str, verdict: str | None) -> tuple[str, str, ArenaUser]:
    author = await _make_arena_user(session, email_prefix="author")
    owner = await _make_arena_user(session, email_prefix="owner")
    problem = await _interactive_problem(session, author, cases=2, validator_type=ProblemValidatorType.STANDARD)
    language = await _make_language(session)
    submission_id, judgment_id = await _make_submission_with_judgment(
        session, owner, problem, language, verdict=verdict, status=status
    )
    failed = status == "FAILED"
    dispatch_id = await insert_dispatch(
        session,
        owner_column=OWNER,
        owner_id=judgment_id,
        state="interrupted" if failed else "completed",
        end_reason="judge_failed" if failed else "verdict",
        current=True,
        judge_mode="standard",
    )
    await insert_cases(
        session,
        dispatch_id,
        [(1, 1, None)] if failed else [(1, 1, Verdict.AC), (2, 1, Verdict.AC)],
        standard=True,
        failure_reason="internal_error",
    )
    await session.commit()
    return submission_id, dispatch_id, owner


@pytest.mark.parametrize(("status", "verdict"), [("DONE", "AC"), ("FAILED", None)])
async def test_admins_see_a_standard_judgment_on_the_full_detail_page(
    session: AsyncSession, status: str, verdict: str | None
) -> None:
    submission_id, dispatch_id, _owner = await _standard(session, status=status, verdict=verdict)
    admin = await _make_arena_user(session, role=ArenaRole.ARENA_ADMIN, email_prefix="admin")
    app = _build_app(session)

    page, cases = await _get(
        app,
        admin,
        f"/submissions/{submission_id}",
        f"/submissions/{submission_id}/diagnostics/dispatches/{dispatch_id}/cases",
    )

    assert page.status_code == 200, page.text
    assert "Judgment diagnostics" in page.text and "standard judge" in page.text
    assert "keeps the conversation of one case only" not in page.text
    assert cases.status_code == 200 and "Not applicable" in cases.text
    if status == "FAILED":
        assert "judge failed" in page.text
        assert "Internal judge error" in cases.text


async def test_owners_never_see_a_standard_judgment_history(session: AsyncSession) -> None:
    submission_id, dispatch_id, owner = await _standard(session, status="DONE", verdict="AC")
    app = _build_app(session)

    page, summary, cases = await _get(
        app,
        owner,
        f"/submissions/{submission_id}",
        f"/submissions/{submission_id}/diagnostics/summary",
        f"/submissions/{submission_id}/diagnostics/dispatches/{dispatch_id}/cases",
    )

    assert page.status_code == 200 and "Judgment diagnostics" not in page.text
    assert (summary.status_code, cases.status_code) == (403, 403)
