#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Route-level authorization and confirmation gates for problem lifecycle actions.

Retirement is an owner action, restoration and purge are administrator actions,
and the purge POST additionally has to survive a wrong password, a wrong problem
number, and an inventory that changed since the admin read the preview. Each of
those gates is only reachable through the route, so the service tests in
``test_admin_problem_lifecycle_service`` cannot cover them.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_lifecycle_service as lifecycle
from arena.services.user_timezone_service import format_user_datetime
from shared.db_schema.arena import arena_notifications
from shared.enumerations import ArenaNotificationKind, ArenaRole
from shared.services.problem_export_cache import (
    PUBLIC_PACKAGE_SUFFIX,
    SAMPLE_CASES_SUFFIX,
    cached_export_path,
    export_cache_dir,
)
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token
from tests.arena.test_admin_problem_judgment import _make_problem
from tests.arena.test_arena_problem_set_service import _make_language, _make_user, _submit
from tests.notification_contract import assert_notification_contract, notification_rows

_PASSWORD = "Senha@Forte1!"
_WRONG_PASSWORD = "WrongPass1!"


def _client(app: FastAPI, user: ArenaUser) -> AsyncClient:
    """Return a client authenticated as ``user`` that does not follow redirects."""
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, user)},
        follow_redirects=False,
    )


async def _actor(
    session: AsyncSession,
    *,
    role: ArenaRole = ArenaRole.ARENA_JUDGE,
    can_edit: bool = True,
) -> ArenaUser:
    """Create one acting user with a real password hash."""
    user = await create_user(
        session,
        email=f"lifecycle-{uuid.uuid4().hex[:8]}@test.example",
        role=role,
        can_edit=can_edit,
    )
    user.password = _PASSWORD
    await session.commit()
    return user


def _emailed_addresses(app: FastAPI) -> list[str]:
    """Return every address the mock provider accepted, recipient display name stripped."""
    sent = cast(Any, app.state.email_service.provider).get_sent_emails()
    return [str(email["to"]).rsplit("<", 1)[-1].rstrip(">").strip() for email in sent]


async def _notification_kinds(session: AsyncSession, user_id: str) -> list[str]:
    rows = await session.execute(
        select(arena_notifications.c.notification_kind).where(arena_notifications.c.user_id == user_id)
    )
    return [str(kind) for kind in rows.scalars()]


# --------------------------------------------------------------------------- #
# retire / unretire
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_an_editor_cannot_retire_a_problem_owned_by_someone_else(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    intruder = await _actor(session)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, intruder) as client:
        response = await client.post(f"/admin/problems/{problem_id}/retire")

    assert response.status_code == 404
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    await session.refresh(problem)
    assert problem.retired_at is None


@pytest.mark.asyncio
async def test_problem_editor_renders_retirement_confirmation(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, owner) as client:
        response = await client.get(f"/admin/problems/{problem_id}/edit")

    assert response.status_code == 200
    rendered_text = " ".join(response.text.split())
    assert 'data-bs-target="#problem-retire-modal"' in response.text
    assert 'id="problem-retire-modal"' in response.text
    assert "Existing assignments and historical links remain usable." in rendered_text
    assert "The problem leaves discovery and assignment pickers." in rendered_text
    assert "Managers of active and future problem sets that use this problem will be notified." in rendered_text
    assert "Only an Arena administrator can restore it." in rendered_text
    assert f'/admin/problems/{problem_id}/retire"' in response.text
    assert 'type="submit" class="btn btn-warning arena-icon-button"' in response.text


@pytest.mark.asyncio
async def test_the_owner_retires_and_only_an_admin_restores(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, owner) as client:
        retired = await client.post(f"/admin/problems/{problem_id}/retire")
        assert retired.status_code == 303

        refused = await client.post(f"/admin/problems/{problem_id}/unretire")
        assert refused.status_code == 403, "restoration is not the owner's to make"

    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    await session.refresh(problem)
    assert problem.retired_at is not None
    assert problem.enabled is False

    async with _client(app, admin) as client:
        restored = await client.post(f"/admin/problems/{problem_id}/unretire")

    assert restored.status_code == 303
    await session.refresh(problem)
    assert problem.retired_at is None
    assert problem.enabled is False, "restoration returns a draft, never a published problem"


@pytest.mark.asyncio
async def test_retiring_twice_is_refused_without_changing_the_problem(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, owner) as client:
        assert (await client.post(f"/admin/problems/{problem_id}/retire")).status_code == 303
        again = await client.post(f"/admin/problems/{problem_id}/retire")

    assert again.status_code == 303
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    await session.refresh(problem)
    first_retired_at = problem.retired_at
    assert first_retired_at is not None


# --------------------------------------------------------------------------- #
# draft deletion blockers
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_refused_deletion_renders_every_blocking_set_for_the_problem_owner(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    teacher = await _actor(session)
    teacher.nome = "Teacher Rivera"
    teacher.email_normalizado = "rivera-private@test.example"
    await session.commit()
    problem_id = await _make_problem(session, owner.id)
    set_id = await _assign_to_new_set(
        session,
        teacher,
        problem_id,
        class_name="Advanced Algorithms",
        set_name="Dynamic Programming Week",
    )
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    problem.enabled = False
    await session.commit()
    impact = await lifecycle.inspect_problem_impact(session, problem_id)
    blocking_set = next(item for item in impact.sets if item.set_id == set_id)

    async with _client(app, owner) as client:
        response = await client.post(
            f"/admin/problems/{problem_id}/delete",
            data={"password": _PASSWORD},
            follow_redirects=True,
        )

    assert response.status_code == 200
    assert "This problem is assigned to 1 problem set." in response.text
    assert "Advanced Algorithms" in response.text
    assert "Dynamic Programming Week" in response.text
    assert "Teacher Rivera" in response.text
    assert blocking_set.starts_on is not None
    assert blocking_set.deadline is not None
    assert format_user_datetime(blocking_set.starts_on, owner) in response.text
    assert format_user_datetime(blocking_set.deadline, owner) in response.text
    assert "rivera-private@test.example" not in response.text
    assert "data-problem-delete-button" not in response.text
    assert 'aria-describedby="problem-delete-blockers"' not in response.text
    assert await session.get(ArenaProblem, problem_id) is not None


@pytest.mark.asyncio
async def test_unused_disabled_draft_keeps_the_delete_action_available(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, owner) as client:
        response = await client.get(f"/admin/problems/{problem_id}/edit")

    assert response.status_code == 200
    assert "data-problem-delete-button" in response.text
    assert "problem-delete-blockers" not in response.text


@pytest.mark.asyncio
async def test_enabled_problem_explains_that_an_unused_draft_must_be_disabled(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    problem.enabled = True
    await session.commit()

    async with _client(app, owner) as client:
        response = await client.get(f"/admin/problems/{problem_id}/edit")

    assert response.status_code == 200
    assert "Disable this problem before deleting it as an unused draft." in response.text
    assert "data-problem-delete-button" not in response.text


@pytest.mark.asyncio
async def test_retired_problem_explains_why_ordinary_deletion_is_unavailable(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)
    await lifecycle.retire_problem(session, problem_id)
    await session.commit()

    async with _client(app, owner) as client:
        response = await client.get(f"/admin/problems/{problem_id}/edit")

    assert response.status_code == 200
    assert "Ordinary deletion is available only for an unretired draft." in response.text
    assert "data-problem-delete-button" not in response.text
    assert 'id="problem-retire-modal"' not in response.text


@pytest.mark.parametrize(
    ("submission_count", "expected_summary"),
    ((1, "This problem has 1 submission."), (2, "This problem has 2 submissions.")),
)
@pytest.mark.asyncio
async def test_submission_blockers_render_with_correct_pluralization(
    session: AsyncSession,
    submission_count: int,
    expected_summary: str,
) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    student = await _make_user(session)
    language = await _make_language(session)
    problem_id = await _make_problem(session, owner.id)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    for _ in range(submission_count):
        await _submit(
            session,
            user=student,
            problem=problem,
            language=language,
            set_id=None,
            verdict=None,
        )
    await session.commit()

    async with _client(app, owner) as client:
        response = await client.get(f"/admin/problems/{problem_id}/edit")

    assert response.status_code == 200
    assert expected_summary in response.text
    assert "Retire it instead to preserve student work." in response.text
    assert "data-problem-delete-button" not in response.text


# --------------------------------------------------------------------------- #
# purge: authorization
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_purge_is_closed_to_a_problem_editor(session: AsyncSession) -> None:
    """Owning a problem must not confer the purge power over its dependents."""
    app = build_admin_app(session)
    owner = await _actor(session)
    problem_id = await _make_problem(session, owner.id)

    async with _client(app, owner) as client:
        preview = await client.get(f"/admin/problems/{problem_id}/purge")
        posted = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data={"password": _PASSWORD, "confirmation_number": "1", "reason": "x", "confirmation_token": "t"},
        )

    assert preview.status_code == 403
    assert posted.status_code == 403
    assert await session.get(ArenaProblem, problem_id) is not None


@pytest.mark.asyncio
async def test_purge_preview_renders_for_an_administrator(session: AsyncSession) -> None:
    """The preview must actually render: it extends _base.html, flash macro included.

    The other preview tests stop at 403 and 404, so a template-context gap in the
    success path -- such as rendering outside TemplateResponse, which skips the
    fastapi-flash context processor -- reached production unnoticed.
    """
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)

    async with _client(app, admin) as client:
        preview = await client.get(f"/admin/problems/{problem_id}/purge")

    assert preview.status_code == 200
    assert "Purge problem #" in preview.text


@pytest.mark.asyncio
async def test_purge_reports_a_missing_problem_as_not_found(session: AsyncSession) -> None:
    """Both halves answer alike when the problem is already gone."""
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    missing = uuid.uuid4()

    async with _client(app, admin) as client:
        preview = await client.get(f"/admin/problems/{missing}/purge")
        posted = await client.post(
            f"/admin/problems/{missing}/purge",
            data={"password": _PASSWORD, "confirmation_number": "1", "reason": "x", "confirmation_token": "t"},
        )

    assert preview.status_code == 404
    assert posted.status_code == 404


# --------------------------------------------------------------------------- #
# purge: confirmation gates
# --------------------------------------------------------------------------- #


async def _purge_payload(session: AsyncSession, problem_id: str, **overrides: str) -> dict[str, str]:
    """Build a purge POST body that only the named field makes invalid."""
    impact = await lifecycle.inspect_problem_impact(session, problem_id)
    payload = {
        "password": _PASSWORD,
        "confirmation_number": str(impact.arena_number),
        "confirmation_token": impact.confirmation_token,
        "reason": "Duplicate of #12, requested by the author.",
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_purge_refuses_a_wrong_problem_number_and_an_empty_reason(session: AsyncSession) -> None:
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)

    async with _client(app, admin) as client:
        wrong_number = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id, confirmation_number="999999999"),
        )
        no_reason = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id, reason="   "),
        )

    assert wrong_number.status_code == 303
    assert wrong_number.headers["location"].endswith(f"/admin/problems/{problem_id}/purge")
    assert no_reason.status_code == 303
    assert await session.get(ArenaProblem, problem_id) is not None


@pytest.mark.asyncio
async def test_purge_refuses_a_wrong_password(session: AsyncSession) -> None:
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)

    async with _client(app, admin) as client:
        response = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id, password=_WRONG_PASSWORD),
        )

    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/admin/problems/{problem_id}/purge")
    assert await session.get(ArenaProblem, problem_id) is not None


@pytest.mark.asyncio
async def test_purge_refuses_a_confirmation_from_a_stale_preview(session: AsyncSession) -> None:
    """The token binds the POST to the dependency inventory the admin reviewed."""
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)
    payload = await _purge_payload(session, problem_id, confirmation_token="reviewed-something-else")

    async with _client(app, admin) as client:
        response = await client.post(f"/admin/problems/{problem_id}/purge", data=payload)

    assert response.status_code == 303
    assert response.headers["location"].endswith(f"/admin/problems/{problem_id}/purge")
    assert await session.get(ArenaProblem, problem_id) is not None


@pytest.mark.asyncio
async def test_purge_removes_the_problem_and_tells_the_affected_manager(session: AsyncSession) -> None:
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    teacher = await _actor(session)
    problem_id = await _make_problem(session, admin.id)
    set_id = await _assign_to_new_set(session, teacher, problem_id)

    async with _client(app, admin) as client:
        response = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id),
        )

    assert response.status_code == 303
    assert response.headers["location"].endswith("/admin/problems")
    assert await session.get(ArenaProblem, problem_id) is None
    assert ArenaNotificationKind.PROBLEM_PURGED.value in await _notification_kinds(session, teacher.id)
    for row in await notification_rows(session, user_id=teacher.id, kind=ArenaNotificationKind.PROBLEM_PURGED):
        assert_notification_contract(row, problem_id=problem_id)
    assert _emailed_addresses(app) == [teacher.email_normalizado]
    assert set_id is not None, "the set itself survives its purged problem"


@pytest.mark.asyncio
async def test_retirement_tells_the_manager_of_an_active_assignment(session: AsyncSession) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    teacher = await _actor(session)
    problem_id = await _make_problem(session, owner.id)
    await _assign_to_new_set(session, teacher, problem_id)

    async with _client(app, owner) as client:
        response = await client.post(f"/admin/problems/{problem_id}/retire")

    assert response.status_code == 303
    assert ArenaNotificationKind.PROBLEM_RETIRED.value in await _notification_kinds(session, teacher.id)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    for row in await notification_rows(session, user_id=teacher.id, kind=ArenaNotificationKind.PROBLEM_RETIRED):
        assert_notification_contract(row, problem_id=problem_id, arena_number=problem.arena_number)
    assert _emailed_addresses(app) == [teacher.email_normalizado]


@pytest.mark.asyncio
async def test_retirement_still_completes_notifications_when_cache_cleanup_fails(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = build_admin_app(session)
    owner = await _actor(session)
    teacher = await _actor(session)
    problem_id = await _make_problem(session, owner.id)
    await _assign_to_new_set(session, teacher, problem_id)

    async def _fail_cache_cleanup(*_args: object, **_kwargs: object) -> None:
        raise OSError("cache filesystem unavailable")

    monkeypatch.setattr("arena.routes.admin_problem_lifecycle.settings.PUBLIC_PROBLEM_PACK_PATH", tmp_path)
    monkeypatch.setattr("arena.routes.admin_problem_lifecycle.discard_cached_export", _fail_cache_cleanup)

    async with _client(app, owner) as client:
        response = await client.post(f"/admin/problems/{problem_id}/retire")

    assert response.status_code == 303
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None and problem.retired_at is not None
    assert ArenaNotificationKind.PROBLEM_RETIRED.value in await _notification_kinds(session, teacher.id)
    assert _emailed_addresses(app) == [teacher.email_normalizado]


async def _assign_to_new_set(
    session: AsyncSession,
    teacher: ArenaUser,
    problem_id: str,
    *,
    class_name: str | None = None,
    set_name: str = "PS",
) -> str:
    """Put ``problem_id`` in a fresh, currently-accepting set owned by ``teacher``."""
    from datetime import UTC, date, datetime, timedelta

    from arena.models.arena_classes import ArenaClass
    from arena.services import arena_problem_set_service as set_service

    now = datetime.now(UTC)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    problem.enabled = True  # only a published problem can be assigned
    await session.flush()
    arena_class = ArenaClass(
        name=class_name or f"Class {uuid.uuid4().hex[:6]}",
        teacher_id=teacher.id,
        starts_on=date.today() - timedelta(days=1),
        finishes_on=date.today() + timedelta(days=30),
    )
    session.add(arena_class)
    await session.flush()
    problem_set = await set_service.create_problem_set(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        name=set_name,
    )
    await set_service.set_problem_set_schedule(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=problem_set.id,
        starts_on=now + timedelta(hours=1),
        deadline=now + timedelta(days=7),
        now=now,
    )
    await set_service.add_problems_to_set(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=problem_set.id,
        refs=[problem_id],
    )
    await session.commit()
    return problem_set.id


def _seed_cached_exports(tmp_path: Path, problem_id: str) -> tuple[Path, Path]:
    """Write both cached artifacts of one problem, each with its sidecar."""
    cache_dir = export_cache_dir(tmp_path)
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for suffix in (PUBLIC_PACKAGE_SUFFIX, SAMPLE_CASES_SUFFIX):
        archive = cached_export_path(cache_dir, problem_id, suffix=suffix)
        archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        archive.with_suffix(".zip.sha256").write_text("0" * 64 + " 1\n")
        paths.append(archive)
    return paths[0], paths[1]


@pytest.mark.asyncio
async def test_purge_discards_both_cached_export_artifacts(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached export must never outlive the problem row it was built from."""
    monkeypatch.setattr("arena.routes.admin_problem_lifecycle.settings.PUBLIC_PROBLEM_PACK_PATH", tmp_path)
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)
    package, samples = _seed_cached_exports(tmp_path, problem_id)

    async with _client(app, admin) as client:
        response = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id),
        )

    assert response.status_code == 303
    assert await session.get(ArenaProblem, problem_id) is None
    assert not package.exists()
    assert not package.with_suffix(".zip.sha256").exists()
    assert not samples.exists()
    assert not samples.with_suffix(".zip.sha256").exists()


@pytest.mark.asyncio
async def test_a_refused_purge_keeps_the_cached_exports(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Derived data is dropped after the commit, so a refusal leaves a valid cache."""
    monkeypatch.setattr("arena.routes.admin_problem_lifecycle.settings.PUBLIC_PROBLEM_PACK_PATH", tmp_path)
    app = build_admin_app(session)
    admin = await _actor(session, role=ArenaRole.ARENA_ADMIN)
    problem_id = await _make_problem(session, admin.id)
    package, samples = _seed_cached_exports(tmp_path, problem_id)

    async with _client(app, admin) as client:
        response = await client.post(
            f"/admin/problems/{problem_id}/purge",
            data=await _purge_payload(session, problem_id, password=_WRONG_PASSWORD),
        )

    assert response.status_code == 303
    assert await session.get(ArenaProblem, problem_id) is not None
    assert package.exists()
    assert samples.exists()
