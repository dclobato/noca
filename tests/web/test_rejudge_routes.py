#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Individual request validation runs before commit or queue publication."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi_flash import setup_flash
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from tests.web._web_templates import web_templates
from tests.web.test_rejudge_audit import _rejudge_run  # noqa: F401
from web.dependencies import get_contest_context
from web.models import Contest, Submission, SubmissionJudgment, User
from web.routes import contest_submissions_review as review


@pytest.mark.parametrize("reason", [None, "", "short", "x" * 501, "  Corrected test input.  "])
async def test_post_reason_validation_and_commit_order(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    rejudge_run: tuple[Submission, SubmissionJudgment],
    monkeypatch: pytest.MonkeyPatch,
    reason: str | None,
) -> None:
    """The real POST rejects invalid input and commits before a valid enqueue."""
    submission, old = rejudge_run
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="tests")
    setup_flash(web_templates())
    app.include_router(review.router)
    app.add_api_route("/review/{slug}/{submission_id}", lambda: None, name="submission_review")
    app.add_api_route("/submissions/{slug}", lambda: None, name="contest_submissions")
    ctx = SimpleNamespace(session=session, contest=running_contest, actor=admin_user)
    app.dependency_overrides[get_contest_context] = lambda: ctx
    app.state.valkey_runtime = None
    enqueue = AsyncMock()
    invalidate = AsyncMock()
    monkeypatch.setattr(review, "enqueue_job", enqueue)
    monkeypatch.setattr(review, "invalidate_contest_result_caches", invalidate)
    commit = AsyncMock(wraps=session.commit)
    monkeypatch.setattr(session, "commit", commit)

    async def assert_committed(*args: object, **kwargs: object) -> None:
        assert commit.await_count == 1

    enqueue.side_effect = assert_committed
    url = f"/c/{running_contest.login_slug}/submissions/{submission.id}/rejudge"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(url, data={"judgment_id": old.id} | ({} if reason is None else {"reason": reason}))
    assert response.status_code == 303
    valid = reason is not None and 10 <= len(reason.strip()) <= 500
    assert commit.await_count == int(valid)
    assert enqueue.await_count == int(valid) and invalidate.await_count == int(valid)
    assert old.status.value == ("SUPERSEDED" if valid else "DONE")
