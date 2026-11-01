#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""List, preview, confirmation and warning of the failure-recovery batch UI (#366)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from tests.web.test_contest_dashboard_solved_template import _render_dashboard
from tests.web.test_contest_submission_diagnostics import _build_app, _client
from tests.web.test_failure_recovery_service import _failed, _held
from tests.web.test_judging_service import _make_language
from web.dependencies import ContestContext
from web.models import Contest, JudgmentRecoveryBatch, Problem, SubmissionJudgment, User
from web.routes import contest_failure_recovery_batches as batches_routes
from web.routes.contest_failure_recovery import router as list_router
from web.routes.contest_failure_recovery_batches import router as batch_router
from web.services.judging_service.failure_selection import InterventionCounts
from web.services.user_read_rate_limit import web_user_read_rate_limit

pytestmark = pytest.mark.asyncio

REASON = "Fixed the missing test assets."


def _app(session: AsyncSession, contest: Contest, actor: User) -> FastAPI:
    app = _build_app(session, ContestContext(contest=contest, session=session, actor=actor))
    app.include_router(list_router)
    app.include_router(batch_router)

    async def _no_limit() -> None:
        return None

    app.dependency_overrides[web_user_read_rate_limit] = _no_limit
    return app


async def _prepared(session: AsyncSession, contest: Contest, admin: User, **form: str) -> str:
    app = _app(session, contest, admin)
    async with _client(app) as client:
        response = await client.post(
            f"/c/{contest.login_slug}/submissions/failures/prepare", data={"selection": "all_filtered", **form}
        )
    assert response.status_code == 303, response.text
    return response.headers["location"].rsplit("/", 1)[-1]


async def test_list_shows_failed_and_held_with_reason_and_context(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    _, failed = await _failed(session, contest_problem, team_user, language)
    failed.error_message = "pool exhausted"
    await _held(session, contest_problem, team_user, language)
    await session.commit()
    async with _client(_app(session, running_contest, admin_user)) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/failures")
        held_only = await client.get(f"/c/{running_contest.login_slug}/submissions/failures?condition=HELD")
    assert page.status_code == 200
    assert "pool exhausted" in page.text and "retry_exhausted" in page.text and "Python 3.14" in page.text
    assert "pool exhausted" not in held_only.text and "retry_exhausted" in held_only.text


@pytest.mark.parametrize("role", ["judge", "team"])
async def test_regular_judge_and_team_are_refused(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    judge_user: User,
    role: str,
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    await session.commit()
    actor = judge_user if role == "judge" else team_user
    async with _client(_app(session, running_contest, actor)) as client:
        listing = await client.get(f"/c/{running_contest.login_slug}/submissions/failures")
        prepared = await client.post(
            f"/c/{running_contest.login_slug}/submissions/failures/prepare", data={"selection": "all_filtered"}
        )
    assert listing.status_code == 403 and prepared.status_code == 403
    assert not (await session.scalars(select(JudgmentRecoveryBatch))).all()


async def test_preview_does_not_mutate_and_confirm_publishes_after_commit(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    language = await _make_language(session)
    for _ in range(2):
        await _failed(session, contest_problem, team_user, language)
    await session.commit()
    batch_id = await _prepared(session, running_contest, admin_user)
    calls: list[str] = []
    real_commit = session.commit

    async def tracked_commit() -> None:
        calls.append("commit")
        await real_commit()

    monkeypatch.setattr(session, "commit", tracked_commit)
    enqueue = AsyncMock(side_effect=lambda *a, **k: calls.append("enqueue"))
    invalidate = AsyncMock(side_effect=lambda *a: calls.append("invalidate"))
    monkeypatch.setattr(batches_routes, "enqueue_job", enqueue)
    monkeypatch.setattr(batches_routes, "invalidate_contest_result_caches", invalidate)
    async with _client(_app(session, running_contest, admin_user)) as client:
        preview = await client.get(f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}")
        assert "Recover 2 judgment(s)" in preview.text and calls == []
        done = await client.post(
            f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}/confirm", data={"reason": REASON}
        )
        again = await client.post(
            f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}/confirm", data={"reason": REASON}
        )
        result = await client.get(f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}")
    assert done.status_code == again.status_code == 303
    assert calls == ["commit", "enqueue", "enqueue", "invalidate"]
    assert all(call.kwargs["priority"] is False for call in enqueue.await_args_list)
    assert all(call.args[1].is_rejudge for call in enqueue.await_args_list)
    assert "2</strong> recoveries registered" in result.text
    queued = (await session.scalars(select(SubmissionJudgment).where(SubmissionJudgment.status == "QUEUED"))).all()
    assert len(queued) == 2


async def test_a_queue_outage_keeps_the_registered_recoveries(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    await session.commit()
    batch_id = await _prepared(session, running_contest, admin_user)
    monkeypatch.setattr(batches_routes, "enqueue_job", AsyncMock(side_effect=ConnectionError("valkey down")))
    monkeypatch.setattr(batches_routes, "invalidate_contest_result_caches", AsyncMock())
    async with _client(_app(session, running_contest, admin_user)) as client:
        response = await client.post(
            f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}/confirm", data={"reason": REASON}
        )
    assert response.status_code == 303
    batch = await session.get(JudgmentRecoveryBatch, batch_id, populate_existing=True)
    assert batch.status == "COMPLETED" and batch.recovered_count == 1
    async with _client(_app(session, running_contest, admin_user)) as client:
        result = await client.get(f"/c/{running_contest.login_slug}/submissions/failures/batches/{batch_id}")
    # The saved result never claims the job reached the queue: publishing may have failed.
    assert "saved as queued in the database" in result.text
    assert "publishing may still be pending" in result.text
    assert "created and queued" not in result.text


async def test_rows_selection_and_cancel(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    first, _ = await _failed(session, contest_problem, team_user, language)
    await _failed(session, contest_problem, team_user, language)
    await session.commit()
    first_id = first.id
    async with _client(_app(session, running_contest, admin_user)) as client:
        prepared = await client.post(
            f"/c/{running_contest.login_slug}/submissions/failures/prepare",
            data={"selection": "rows", "submission_ids": [first_id]},
        )
        batch_url = prepared.headers["location"]
        cancelled = await client.post(f"{batch_url}/cancel")
    batch_id = batch_url.rsplit("/", 1)[-1]
    assert prepared.status_code == cancelled.status_code == 303
    assert await session.get(JudgmentRecoveryBatch, batch_id) is None
    assert first_id and (await session.scalars(select(SubmissionJudgment))).all()


async def test_dashboard_warning_for_operators_only() -> None:
    counts = InterventionCounts(failed=3, held=2)
    operator = _render_dashboard(RoleEnum.ADMIN, [], counts)
    team = _render_dashboard(RoleEnum.TEAM, [], None)
    assert "5 submission(s) need an operator" in operator and "3 failed, 2 held" in operator
    assert "failure_recovery_list" in operator
    assert "need an operator" not in team
    assert "need an operator" not in _render_dashboard(RoleEnum.ADMIN, [], InterventionCounts(0, 0))
