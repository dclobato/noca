#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena force-rejudge eligibility: service and route (#372).

The older happy-path tests (``DONE`` superseded, ``SUPERSEDED`` ignored, missing
rows) live in ``test_admin_submissions_route.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi_flash import get_flash_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from arena.database import get_db
from arena.dependencies.admin import require_arena_admin
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_submissions import ArenaSubmission, ArenaSubmissionJudgment
from arena.models.arena_users import ArenaUser
from arena.routes.submission_rejudge import router as submission_rejudge_router
from arena.services import admin_submission_service
from arena.services.admin_submission_service import ArenaRejudgeInFlightError
from shared.enumerations import ArenaRole, JudgmentStatus, ProblemValidatorType, Verdict
from web.models.language import Language

pytestmark = pytest.mark.asyncio

_TOKEN = "worker-test:attempt-1"
_IN_FLIGHT = [JudgmentStatus.QUEUED, JudgmentStatus.DISPATCHED, JudgmentStatus.JUDGING]


async def _seed(
    session: AsyncSession,
    status: JudgmentStatus,
    *,
    held: bool = False,
    attempt_token: str | None = _TOKEN,
) -> tuple[str, str]:
    """Insert one submission whose only judgment is in ``status``; return both ids."""
    user = ArenaUser(
        id=str(uuid.uuid4()),
        nome="Rejudge User",
        dta_nascimento=date(2000, 1, 1),
        consentimento_responsavel=True,
        role=ArenaRole.ARENA_USER,
        ativo=True,
        email_confirmado=True,
        session_version=0,
        precisa_trocar_senha=False,
        usa_2fa=False,
        com_foto=False,
        ai_backend_credits=0,
        user_rating=0,
        solved_problems=0,
    )
    user.email = f"rejudge_{uuid.uuid4().hex[:6]}@test.example"
    user.password = "TestPass1!"
    language = Language(
        id=f"rejudge-{uuid.uuid4().hex[:6]}",
        name="Test Lang",
        icon="python",
        compile_image="img:compile",
        run_image="img:run",
        compile_cmd=["true"],
        run_cmd=["true"],
        source_filename="source.py",
        artifact_path="/sandbox/source.py",
        artifact_is_source=True,
        compile_timeout_s=10.0,
        active=True,
    )
    session.add_all([user, language])
    await session.flush()
    problem = ArenaProblem(
        title=f"Rejudge {uuid.uuid4().hex[:6]}",
        owner_id=user.id,
        problem_statement="<p>Test.</p>",
        validator_type=ProblemValidatorType.STANDARD,
    )
    session.add(problem)
    await session.flush()
    submission = ArenaSubmission(
        user_id=user.id,
        problem_id=problem.id,
        language_id=language.id,
        source_code="print(1)",
        source_hash="a" * 64,
        source_size_bytes=8,
    )
    session.add(submission)
    await session.flush()
    terminal_with_verdict = status == JudgmentStatus.DONE
    judgment = ArenaSubmissionJudgment(
        submission_id=submission.id,
        status=status.value,
        attempt_token=attempt_token,
        worker_id="worker-1" if attempt_token else None,
        autojudge_verdict=Verdict.AC.value if terminal_with_verdict else None,
        final_verdict=Verdict.AC.value if terminal_with_verdict else None,
        held_at=datetime.now(UTC) - timedelta(minutes=5) if held else None,
        hold_reason="retry_exhausted" if held else None,
    )
    session.add(judgment)
    await session.commit()
    return submission.id, judgment.id


async def _rows(session: AsyncSession, submission_id: str) -> list[tuple[str, str, str | None, str | None]]:
    """Return ``(id, status, attempt_token, worker_id)`` per judgment, oldest first."""
    session.expire_all()
    result = await session.execute(
        select(
            ArenaSubmissionJudgment.id,
            ArenaSubmissionJudgment.status,
            ArenaSubmissionJudgment.attempt_token,
            ArenaSubmissionJudgment.worker_id,
        )
        .where(ArenaSubmissionJudgment.submission_id == submission_id)
        .order_by(ArenaSubmissionJudgment.created_at)
    )
    return [(row.id, row.status, row.attempt_token, row.worker_id) for row in result]


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", _IN_FLIGHT)
async def test_an_in_flight_judgment_is_refused_without_changes(session: AsyncSession, status: JudgmentStatus) -> None:
    submission_id, judgment_id = await _seed(session, status)

    with pytest.raises(ArenaRejudgeInFlightError):
        await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    await session.rollback()

    assert await _rows(session, submission_id) == [(judgment_id, status.value, _TOKEN, "worker-1")]


@pytest.mark.parametrize("status", [JudgmentStatus.QUEUED, JudgmentStatus.JUDGING])
async def test_a_held_judgment_is_superseded_and_loses_its_claim(session: AsyncSession, status: JudgmentStatus) -> None:
    submission_id, judgment_id = await _seed(session, status, held=True)

    job = await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    await session.commit()

    assert job is not None
    assert await _rows(session, submission_id) == [
        (judgment_id, JudgmentStatus.SUPERSEDED.value, None, None),
        (job.judgment_id, JudgmentStatus.QUEUED.value, None, None),
    ]


@pytest.mark.parametrize("status", [JudgmentStatus.DONE, JudgmentStatus.FAILED])
async def test_a_finished_judgment_is_superseded_keeping_its_token(
    session: AsyncSession, status: JudgmentStatus
) -> None:
    """The diagnostics view marks the owner's current dispatch by this token."""
    submission_id, judgment_id = await _seed(session, status)

    job = await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    await session.commit()

    assert job is not None
    rows = await _rows(session, submission_id)
    assert rows[0] == (judgment_id, JudgmentStatus.SUPERSEDED.value, _TOKEN, "worker-1")
    assert rows[1][1] == JudgmentStatus.QUEUED.value


async def test_a_repeated_force_rejudge_is_refused(session: AsyncSession) -> None:
    """The first call leaves a QUEUED replacement, which the second call refuses."""
    submission_id, _ = await _seed(session, JudgmentStatus.DONE)
    assert await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    await session.commit()

    with pytest.raises(ArenaRejudgeInFlightError):
        await admin_submission_service.force_rejudge_arena_submission(session, submission_id=submission_id)
    await session.rollback()

    statuses = [row[1] for row in await _rows(session, submission_id)]
    assert statuses == [JudgmentStatus.SUPERSEDED.value, JudgmentStatus.QUEUED.value]


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


def _build_app(session: AsyncSession) -> FastAPI:
    """Mount the force-rejudge router with an admin and a detail page that shows flashes."""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
    app.include_router(submission_rejudge_router)

    @app.get("/submissions/{submission_id}", name="arena_submission_detail")
    async def _detail(submission_id: str, request: Request) -> Response:
        messages = get_flash_service(request).get_flashed_messages(with_categories=True)
        return Response(" | ".join(f"{category}: {message}" for category, message in messages))

    async def _get_db_override() -> Any:
        yield session

    async def _admin() -> SimpleNamespace:
        return SimpleNamespace(id="admin-1", role=ArenaRole.ARENA_ADMIN)

    app.dependency_overrides[get_db] = _get_db_override
    app.dependency_overrides[require_arena_admin] = _admin
    app.state.valkey_runtime = object()
    return app


async def _post(app: FastAPI, submission_id: str) -> tuple[int, str]:
    """POST the force rejudge, then follow the redirect to read its flash."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/submissions/{submission_id}/force-rejudge", follow_redirects=False)
        landing = await client.get(response.headers["location"])
    return response.status_code, landing.text


async def test_the_route_refuses_an_in_flight_judgment(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    submission_id, judgment_id = await _seed(session, JudgmentStatus.JUDGING)
    enqueue = AsyncMock()
    monkeypatch.setattr("arena.routes.submission_rejudge.enqueue_arena_submission_job", enqueue)

    status_code, landing = await _post(_build_app(session), submission_id)

    assert status_code == 303
    assert landing.startswith("warning: This submission is still being judged.")
    enqueue.assert_not_awaited()
    assert await _rows(session, submission_id) == [(judgment_id, JudgmentStatus.JUDGING.value, _TOKEN, "worker-1")]


async def test_the_route_queues_a_done_submission(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    submission_id, _ = await _seed(session, JudgmentStatus.DONE)
    enqueue = AsyncMock()
    monkeypatch.setattr("arena.routes.submission_rejudge.enqueue_arena_submission_job", enqueue)

    status_code, landing = await _post(_build_app(session), submission_id)

    assert status_code == 303
    assert "success: Submission queued for a fresh judgment." in landing
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[1].submission_id == submission_id
