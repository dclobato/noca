#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route tests for the per-problem-set language policy (issue #316).

Covers the management page and its POST, the problem-detail language selector
(flagged, never filtered, for the opt-in tie; filtered for a mandatory tie) and
the server refusal of a manipulated submission.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problem_sets import ArenaProblemSet
from arena.services.arena_class_service import create_class
from arena.services.arena_problem_set_language_service import load_language_policy, update_language_policy
from shared.db_schema.arena import arena_class_memberships, arena_problem_set_problems, arena_submissions
from shared.enumerations import ArenaClassMembershipStatus, ArenaProblemSetLanguageMode, ArenaRole
from tests.arena import test_arena_classes_routes as classes_routes
from tests.arena import test_arena_problem_detail_routes as detail_routes
from web.models.language import Language


async def _language(session: AsyncSession, name: str) -> Language:
    language = Language(
        id=f"policy-{uuid.uuid4().hex[:8]}",
        name=name,
        icon="test",
        compile_image="noca/test:compile",
        run_image="noca/test:run",
        compile_cmd=["true"],
        run_cmd=["true"],
        source_filename="main.txt",
        artifact_path="/sandbox/main.txt",
        artifact_is_source=True,
        compile_timeout_s=10.0,
        active=True,
    )
    session.add(language)
    await session.flush()
    return language


async def _restrict(session: AsyncSession, teacher, problem_set: ArenaProblemSet, language_ids: list[str]) -> None:
    await update_language_policy(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=problem_set.class_id,
        set_id=problem_set.id,
        mode="SELECTED",
        language_ids=language_ids,
        now=datetime.now(UTC),
    )
    await session.commit()


# ── Management page ──────────────────────────────────────────────────────────


async def _managed_set(session: AsyncSession, *, frozen: bool = False):
    judge = await classes_routes._create_user(
        session, name="Judge", email=f"judge-{uuid.uuid4().hex[:6]}@test.example", role=ArenaRole.ARENA_JUDGE
    )
    arena_class = await create_class(
        session,
        actor_id=judge.id,
        actor_role=judge.role,
        name="Policy Class",
        starts_on=classes_routes.TODAY,
        finishes_on=classes_routes.TODAY + timedelta(days=10),
    )
    # Closed through the freeze: SQLite returns naive datetimes, which the manage
    # route's deadline comparison cannot take.
    problem_set = ArenaProblemSet(
        class_id=arena_class.id, name="Week 1", membership_frozen_at=datetime.now(UTC) if frozen else None
    )
    session.add(problem_set)
    await session.commit()
    return judge, arena_class, problem_set


def _client(app, user) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": classes_routes._token(app, user)},
    )


@pytest.mark.asyncio
async def test_manage_page_shows_the_policy_form(session: AsyncSession) -> None:
    judge, arena_class, problem_set = await _managed_set(session)
    python = await _language(session, "Policy Python")
    await session.commit()
    app = classes_routes._build_app(session)
    async with _client(app, judge) as client:
        response = await client.get(f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/problems")
    assert response.status_code == 200
    assert "data-language-policy-form" in response.text
    assert re.search(r'value="ALL"\s+data-language-mode\s+checked', response.text)
    assert f'value="{python.id}"' in response.text
    assert "read-only while the problem set is closed" not in response.text


@pytest.mark.asyncio
async def test_owner_saves_a_selection(session: AsyncSession) -> None:
    judge, arena_class, problem_set = await _managed_set(session)
    python = await _language(session, "Policy Python")
    await session.commit()
    app = classes_routes._build_app(session)
    async with _client(app, judge) as client:
        response = await client.post(
            f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/languages",
            data={"language_mode": "SELECTED", "language_ids": [python.id]},
        )
    assert response.status_code == 303
    policy = await load_language_policy(session, problem_set.id)
    assert (policy.mode, policy.selected_ids) == (ArenaProblemSetLanguageMode.SELECTED, {python.id})


@pytest.mark.asyncio
async def test_another_teacher_is_forbidden_and_a_mismatched_class_is_not_found(session: AsyncSession) -> None:
    _judge, arena_class, problem_set = await _managed_set(session)
    other, other_class, _other_set = await _managed_set(session)
    app = classes_routes._build_app(session)
    async with _client(app, other) as client:
        forbidden = await client.post(
            f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/languages", data={"language_mode": "ALL"}
        )
        mismatched = await client.post(
            f"/classes/{other_class.id}/problem-sets/{problem_set.id}/languages", data={"language_mode": "ALL"}
        )
    assert forbidden.status_code == 403
    assert mismatched.status_code == 404


@pytest.mark.asyncio
async def test_a_closed_set_is_read_only(session: AsyncSession) -> None:
    judge, arena_class, problem_set = await _managed_set(session, frozen=True)
    python = await _language(session, "Policy Python")
    await session.commit()
    app = classes_routes._build_app(session)
    async with _client(app, judge) as client:
        page = await client.get(f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/problems")
        saved = await client.post(
            f"/classes/{arena_class.id}/problem-sets/{problem_set.id}/languages",
            data={"language_mode": "SELECTED", "language_ids": [python.id]},
            follow_redirects=True,
        )
    assert "read-only while the problem set is closed" in page.text
    assert re.search(r"<fieldset\s+disabled", page.text)
    assert "closed problem set cannot be changed" in saved.text
    assert (await load_language_policy(session, problem_set.id)).mode is ArenaProblemSetLanguageMode.ALL


# ── Problem detail and submission ────────────────────────────────────────────


async def _student_scene(session: AsyncSession, *, retired: bool = False, preferred: bool = False):
    author = await detail_routes._create_user(
        session, name="Author", email=f"author-{uuid.uuid4().hex[:6]}@test.example", role=ArenaRole.ARENA_JUDGE
    )
    teacher = await detail_routes._create_user(
        session, name="Teacher", email=f"teacher-{uuid.uuid4().hex[:6]}@test.example", role=ArenaRole.ARENA_JUDGE
    )
    student = await detail_routes._create_user(
        session, name="Student", email=f"student-{uuid.uuid4().hex[:6]}@test.example", role=ArenaRole.ARENA_USER
    )
    allowed = await _language(session, "Allowed Lang")
    other = await _language(session, "Other Lang")
    problem = await detail_routes._create_enabled_problem(session, author, title="Policy Problem")
    arena_class, problem_set = await detail_routes._create_problem_set(
        session, teacher=teacher, name="Policy Set", deadline=datetime.now(UTC) + timedelta(days=5)
    )
    await _enrol_and_assign(session, arena_class.id, problem_set.id, student.id, problem.id)
    await _restrict(session, teacher, problem_set, [allowed.id])
    if retired:
        problem.retired_at = datetime.now(UTC)
        problem.enabled = False
    if preferred:
        student.preferred_language_id = other.id
    await session.commit()
    return student, problem, problem_set, allowed, other, teacher


async def _enrol_and_assign(session: AsyncSession, class_id: str, set_id: str, user_id: str, problem_id: str) -> None:
    await session.execute(
        arena_class_memberships.insert().values(
            class_id=class_id,
            user_id=user_id,
            event_date=date.today() - timedelta(days=1),
            status=ArenaClassMembershipStatus.ACTIVE.value,
        )
    )
    await session.execute(arena_problem_set_problems.insert().values(problem_set_id=set_id, problem_id=problem_id))


async def _detail(session: AsyncSession, student, problem) -> str:
    app = detail_routes._build_problem_detail_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": detail_routes._login_token(app, student)},
    ) as client:
        response = await client.get(f"/problems/{problem.arena_number}")
    assert response.status_code == 200
    return response.text


def _option(html: str, language_id: str) -> str | None:
    match = re.search(rf'<option value="{re.escape(language_id)}"[^>]*>', html)
    return match.group(0) if match else None


@pytest.mark.asyncio
async def test_opt_in_flags_but_never_filters_the_languages(session: AsyncSession) -> None:
    student, problem, _set, allowed, other, _teacher = await _student_scene(session, preferred=True)
    html = await _detail(session, student, problem)
    allowed_option, other_option = _option(html, allowed.id), _option(html, other.id)
    assert allowed_option is not None and 'data-set-allowed="1"' in allowed_option
    assert other_option is not None and 'data-set-allowed="0"' in other_option
    assert "disabled" not in other_option
    # The preferred language stays preselected even though the set excludes it.
    assert "selected" in other_option
    assert "Accepted languages for this problem set: Allowed Lang." in html
    assert 'id="language-policy-message"' in html
    assert "problem-language-policy.js" in html


@pytest.mark.asyncio
async def test_a_mandatory_tie_offers_only_the_allowed_languages(session: AsyncSession) -> None:
    student, problem, _set, allowed, other, _teacher = await _student_scene(session, retired=True)
    html = await _detail(session, student, problem)
    assert _option(html, allowed.id) is not None
    assert _option(html, other.id) is None
    assert not re.search(r'id="submit-btn"[^>]*disabled', html)


@pytest.mark.asyncio
async def test_a_mandatory_tie_without_an_available_language_blocks_submit(session: AsyncSession) -> None:
    student, problem, _set, allowed, _other, _teacher = await _student_scene(session, retired=True)
    allowed.active = False
    await session.commit()
    html = await _detail(session, student, problem)
    assert "None of the languages this problem set accepts is available right now." in html
    assert re.search(r'id="submit-btn"[^>]*\n?[^>]*disabled', html)


@pytest.mark.asyncio
async def test_the_form_uses_the_policy_of_the_set_it_ties_to(session: AsyncSession) -> None:
    student, problem, _set, allowed, other, teacher = await _student_scene(session)
    later_class, later_set = await detail_routes._create_problem_set(
        session, teacher=teacher, name="Later Set", deadline=datetime.now(UTC) + timedelta(days=20), class_name="Two"
    )
    await _enrol_and_assign(session, later_class.id, later_set.id, student.id, problem.id)
    await _restrict(session, teacher, later_set, [other.id])
    html = await _detail(session, student, problem)
    # The earliest deadline drives the opt-in; its policy alone flags the options.
    assert "Policy Set" in html
    assert 'data-set-allowed="1"' in (_option(html, allowed.id) or "")
    assert 'data-set-allowed="0"' in (_option(html, other.id) or "")


@pytest.mark.asyncio
async def test_a_manipulated_post_is_refused_and_nothing_is_enqueued(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import arena.routes.problems as problems_module

    student, problem, problem_set, _allowed, other, _teacher = await _student_scene(session)
    enqueue = AsyncMock()
    monkeypatch.setattr(problems_module, "enqueue_arena_submission_job", enqueue)
    app = detail_routes._build_problem_detail_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": detail_routes._login_token(app, student)},
    ) as client:
        response = await client.post(
            f"/problems/{problem.arena_number}/submit",
            data={"language_id": other.id, "source_code": "print(1)\n", "problem_set_id": problem_set.id},
            follow_redirects=True,
        )
    assert response.status_code == 200
    assert "This language is not allowed in this problem set." in response.text
    count = await session.scalar(
        select(func.count()).select_from(arena_submissions).where(arena_submissions.c.problem_id == problem.id)
    )
    assert count == 0
    enqueue.assert_not_awaited()
