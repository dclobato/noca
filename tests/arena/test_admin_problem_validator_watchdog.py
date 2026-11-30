#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The interactive watchdog note on the Arena validator page.

Arena has no per-language limits or repetitions, so the whole-case budget every
submission receives is the problem's own time limit.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblemCustomValidator
from arena.services import admin_problem_service
from shared.enumerations import ArenaRole, CustomValidatorActiveState, ProblemValidatorType
from shared.services.valkey_service.worker_presence import WorkerClass, publish_worker_presence
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token
from web.models.language import Language


async def _problem(session: AsyncSession, owner_id: str, *, time_limit_ms: int) -> str:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner_id,
        title="Guessing Game",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=time_limit_ms,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.INTERACTIVE,
    )
    await session.commit()
    return problem.id


async def _attach_validator(session: AsyncSession, problem_id: str) -> None:
    language = Language(
        id=f"wd-{uuid.uuid4().hex[:8]}",
        name="Watchdog Test Language",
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
    session.add(
        ArenaProblemCustomValidator(
            validator_type=ProblemValidatorType.INTERACTIVE,
            problem_id=problem_id,
            active_language_id=language.id,
            active_source="print('validator')\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    await session.commit()


async def _publish_judge(client: Any, worker_id: str, seconds: int | None) -> None:
    await publish_worker_presence(
        client,
        worker_class=WorkerClass.AUTOJUDGE,
        worker_id=worker_id,
        started_at=datetime(2026, 9, 19, 12, 0, tzinfo=UTC),
        ttl_seconds=60,
        interactive_watchdog_seconds=seconds,
    )


async def _render(session: AsyncSession, email: str, *, time_limit_ms: int, runtime: Any | None, source: bool) -> str:
    app = build_admin_app(session)
    if runtime is not None:
        app.state.valkey_runtime = runtime
    judge = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    problem_id = await _problem(session, judge.id, time_limit_ms=time_limit_ms)
    if source:
        await _attach_validator(session, problem_id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, judge)},
        follow_redirects=False,
    ) as client:
        response = await client.get(f"/admin/problems/{problem_id}/judgment/validator")
    assert response.status_code == 200
    return response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("time_limit_ms", "warns"), [(59_999, False), (60_000, True), (60_001, True)])
async def test_the_single_run_budget_is_compared_with_the_lowest_live_watchdog(
    session: AsyncSession, valkey_client: Any, time_limit_ms: int, warns: bool
) -> None:
    await _publish_judge(valkey_client, "judge-a", 300)
    await _publish_judge(valkey_client, "judge-b", 60)

    text = await _render(
        session,
        f"arena-wd-{time_limit_ms}@test.example",
        time_limit_ms=time_limit_ms,
        runtime=valkey_client,
        source=False,
    )

    assert "The lowest safety watchdog among the currently live judges is" in text
    assert "<strong>60 s</strong> per test-case attempt" in text
    assert ("alert-warning" in text) is warns
    if warns:
        assert f"all languages: {time_limit_ms} ms" in text


@pytest.mark.asyncio
async def test_the_note_is_shown_when_validator_source_exists(session: AsyncSession, valkey_client: Any) -> None:
    """It is about the problem's limits, not the upload form, so it stays after an upload."""
    await _publish_judge(valkey_client, "judge-a", 60)

    text = await _render(
        session, "arena-wd-source@test.example", time_limit_ms=1000, runtime=valkey_client, source=True
    )

    assert "Download validator source" in text
    assert "<strong>60 s</strong> per test-case attempt" in text


@pytest.mark.asyncio
async def test_the_page_reports_unknown_when_no_judge_is_live(session: AsyncSession, valkey_client: Any) -> None:
    text = await _render(
        session, "arena-wd-none@test.example", time_limit_ms=900_000, runtime=valkey_client, source=False
    )

    assert "<strong>unknown</strong>: no judge is online." in text
    assert "alert-warning" not in text


@pytest.mark.asyncio
async def test_the_page_reports_unknown_when_a_live_judge_does_not_publish(
    session: AsyncSession, valkey_client: Any
) -> None:
    await _publish_judge(valkey_client, "judge-new", 600)
    await _publish_judge(valkey_client, "judge-old", None)

    text = await _render(
        session, "arena-wd-mixed@test.example", time_limit_ms=1000, runtime=valkey_client, source=False
    )

    assert "1 of 2 live judges do not report it." in text


@pytest.mark.asyncio
async def test_the_page_still_renders_when_presence_cannot_be_read(session: AsyncSession) -> None:
    """The harness's offline Valkey stand-in has no presence API, as a broken runtime would."""
    text = await _render(session, "arena-wd-offline@test.example", time_limit_ms=1000, runtime=None, source=False)

    assert "status could not be read." in text
