#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorization tests for the student-facing Arena class page."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_classes import ArenaClassMembership
from arena.services.arena_class_service import create_class
from shared.enumerations import ArenaClassMembershipStatus, ArenaRole
from tests.arena.test_arena_class_detail_routes import _user
from tests.arena.test_arena_class_manage_routes import _class, _client, _judge
from tests.arena.test_arena_classes_routes import TODAY, _build_app, _create_user, _enroll, _token

# --------------------------------------------------------------------------
# Authorization (moved unchanged from test_arena_classes_routes.py)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_class_detail_allows_admin_teacher_active_member_and_self_reg(session: AsyncSession) -> None:
    teacher = await _create_user(session, name="Teacher", email="teacher-cd@test.example", role=ArenaRole.ARENA_JUDGE)
    admin = await _create_user(session, name="Admin", email="admin-cd@test.example", role=ArenaRole.ARENA_ADMIN)
    member = await _create_user(session, name="Member", email="member-cd@test.example", role=ArenaRole.ARENA_USER)
    outsider = await _create_user(session, name="Outsider", email="outsider-cd@test.example", role=ArenaRole.ARENA_USER)
    arena_class = await create_class(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        name="Detail Class",
        starts_on=TODAY,
        finishes_on=TODAY + timedelta(days=10),
    )
    await _enroll(session, arena_class.id, member.id)
    await session.commit()

    app = _build_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as public_client:
        no_auth = await public_client.get(f"/classes/{arena_class.id}")
    assert no_auth.status_code == 303

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, admin)},
    ) as admin_client:
        admin_resp = await admin_client.get(f"/classes/{arena_class.id}")
    assert admin_resp.status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, teacher)},
    ) as teacher_client:
        teacher_resp = await teacher_client.get(f"/classes/{arena_class.id}")
    assert teacher_resp.status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, member)},
    ) as member_client:
        member_resp = await member_client.get(f"/classes/{arena_class.id}")
    assert member_resp.status_code == 200

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, outsider)},
    ) as outsider_client:
        outsider_resp = await outsider_client.get(f"/classes/{arena_class.id}")
    assert outsider_resp.status_code == 403


@pytest.mark.asyncio
async def test_class_detail_allows_prospective_student_when_self_registration_open(
    session: AsyncSession,
) -> None:
    teacher = await _create_user(session, name="Teacher", email="teacher-open@test.example", role=ArenaRole.ARENA_JUDGE)
    prospective = await _create_user(
        session, name="Prospective", email="prospective@test.example", role=ArenaRole.ARENA_USER
    )
    member = await _create_user(
        session,
        name="Registered",
        email="registered-open@test.example",
        role=ArenaRole.ARENA_USER,
    )
    admin_member = await _create_user(
        session,
        name="Registered Admin",
        email="registered-admin-open@test.example",
        role=ArenaRole.ARENA_ADMIN,
    )
    arena_class = await create_class(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        name="Open Class",
        starts_on=TODAY,
        finishes_on=TODAY + timedelta(days=10),
        allow_self_registration=True,
    )
    await _enroll(session, arena_class.id, member.id)
    await _enroll(session, arena_class.id, admin_member.id)
    await session.commit()

    app = _build_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, prospective)},
    ) as client:
        response = await client.get(f"/classes/{arena_class.id}")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, member)},
    ) as client:
        member_response = await client.get(f"/classes/{arena_class.id}")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, admin_member)},
    ) as client:
        admin_member_response = await client.get(f"/classes/{arena_class.id}")

    assert response.status_code == 200
    assert "Open Class" in response.text
    assert "Ask registration" in response.text
    assert member_response.status_code == 200
    assert "Ask registration" not in member_response.text
    assert "Registered" in member_response.text
    assert admin_member_response.status_code == 200
    assert "Ask registration" not in admin_member_response.text
    assert "Registered" in admin_member_response.text


@pytest.mark.asyncio
async def test_class_detail_forbids_prospective_student_when_self_registration_closed(
    session: AsyncSession,
) -> None:
    teacher = await _create_user(
        session, name="Teacher2", email="teacher-closed@test.example", role=ArenaRole.ARENA_JUDGE
    )
    prospective = await _create_user(
        session, name="Prospective2", email="prospective2@test.example", role=ArenaRole.ARENA_USER
    )
    arena_class = await create_class(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        name="Closed Class",
        starts_on=TODAY,
        finishes_on=TODAY + timedelta(days=10),
        allow_self_registration=False,
    )
    await session.commit()

    app = _build_app(session)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _token(app, prospective)},
    ) as client:
        response = await client.get(f"/classes/{arena_class.id}")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_authorization_does_not_depend_on_the_tab(session: AsyncSession) -> None:
    judge = await _judge(session, "auth-tab")
    closed = await _class(session, judge, name="Closed")
    outsider = await _user(session, "outsider-tab")
    removed = await _user(session, "removed-tab")
    for days_ago, status in ((2, ArenaClassMembershipStatus.ACTIVE), (1, ArenaClassMembershipStatus.REMOVED)):
        session.add(
            ArenaClassMembership(
                class_id=closed.id,
                user_id=removed.id,
                event_date=TODAY - timedelta(days=days_ago),
                status=status.value,
            )
        )
    await session.commit()
    url = f"/classes/{closed.id}?tab=problem-sets"

    app = _build_app(session)
    async with _client(app) as client:
        guest = await client.get(url, follow_redirects=False)
    assert guest.status_code == 303
    assert guest.headers["location"].startswith("http://testserver/auth/login")

    for user in (outsider, removed):
        async with _client(app, user) as client:
            response = await client.get(url, follow_redirects=False)
        assert response.status_code == 403, user.email_normalizado

    async with _client(app, judge) as client:
        missing = await client.get(f"/classes/{uuid.uuid4()}?tab=problem-sets", follow_redirects=False)
    assert missing.status_code == 404
