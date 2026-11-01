#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Review page and POST route for recovering a FAILED judgment (#364)."""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock

import pytest
from httpx import Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, Verdict
from shared.services.valkey_service import ValkeyRuntime
from tests.web.test_contest_submission_diagnostics import _build_app, _client, _standard_judgment
from web.dependencies import ContestContext
from web.models import Contest, SubmissionJudgment, User
from web.routes import contest_submissions_review as review

pytestmark = pytest.mark.asyncio

REASON = "Fixed the missing test assets."


async def _judgment_id(session: AsyncSession, submission_id: str) -> str:
    """Return the id of the single judgment seeded for a submission."""
    return str(
        await session.scalar(select(SubmissionJudgment.id).where(SubmissionJudgment.submission_id == submission_id))
    )


@pytest.mark.parametrize(
    ("status", "verdict", "expected", "absent"),
    [
        (JudgmentStatus.FAILED, None, "Recover Submission", "Rejudge Submission"),
        (JudgmentStatus.DONE, Verdict.WA, "Rejudge Submission", "Recover Submission"),
    ],
)
async def test_review_page_offers_the_action_with_text_for_the_state(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    status: JudgmentStatus,
    verdict: Verdict | None,
    expected: str,
    absent: str,
) -> None:
    """The control names the judgment shown and, for FAILED, does not render a missing verdict."""
    submission_id, _ = await _standard_judgment(session, running_contest, team_user, status=status, verdict=verdict)
    judgment_id = await _judgment_id(session, submission_id)
    if verdict is not None:
        # The seed leaves the verdict to human confirmation; this test needs a settled one.
        await session.execute(
            update(SubmissionJudgment).where(SubmissionJudgment.id == judgment_id).values(final_verdict=verdict)
        )
        await session.commit()
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=admin_user))
    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")
    assert page.status_code == 200, page.text
    assert expected in page.text and absent not in page.text
    assert f'name="judgment_id" value="{judgment_id}"' in page.text


async def test_review_page_hides_the_action_from_a_regular_judge(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    """Only the chief judge and admins may recover."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")
    assert page.status_code == 200 and "Recover Submission" not in page.text


async def test_review_page_spans_the_viewport_with_tinted_accordion_headers(
    session: AsyncSession, running_contest: Contest, team_user: User, admin_user: User
) -> None:
    """Review is full width at 9/3, and its accordions let the card header tint show."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=admin_user))
    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")
    assert page.status_code == 200
    assert 'class="container-fluid px-4 py-5"' in page.text
    assert 'class="col-lg-9"' in page.text and 'class="col-lg-3"' in page.text
    assert '<div class="accordion-item border-0 bg-transparent">' in page.text
    assert '<div class="accordion-item border-0">' not in page.text
    history = page.text.split('id="judging-history-collapse"', 1)[1].split(">", 1)[0]
    assert 'class="accordion-collapse collapse"' in history, "Judging History must start collapsed"


def _flash_messages(response: Response) -> str:
    """Return the flash text stored in the signed session cookie of a response."""
    cookie = response.cookies.get("session", "")
    payload = cookie.split(".")[0]
    return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()


async def _post_recovery(
    session: AsyncSession,
    contest: Contest,
    admin: User,
    monkeypatch: pytest.MonkeyPatch,
    submission_id: str,
    data: dict[str, str],
    *,
    enqueue: AsyncMock | None,
    invalidate: AsyncMock | None = None,
    runtime: object | None = None,
) -> Response:
    """POST the recovery; ``enqueue=None`` keeps the real ``enqueue_job`` (use with a real runtime)."""
    app = _build_app(session, ContestContext(contest=contest, session=session, actor=admin))
    if runtime is not None:
        app.state.valkey_runtime = runtime
    if enqueue is not None:
        monkeypatch.setattr(review, "enqueue_job", enqueue)
    monkeypatch.setattr(review, "invalidate_contest_result_caches", invalidate or AsyncMock())
    async with _client(app) as client:
        return await client.post(
            f"/c/{contest.login_slug}/submissions/{submission_id}/rejudge", data=data, follow_redirects=False
        )


async def test_post_recovers_and_publishes_after_commit(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid request supersedes the FAILED judgment and publishes the successor once."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    failed_id = await _judgment_id(session, submission_id)
    enqueue = AsyncMock()
    response = await _post_recovery(
        session,
        running_contest,
        admin_user,
        monkeypatch,
        submission_id,
        {"reason": REASON, "judgment_id": failed_id},
        enqueue=enqueue,
    )
    assert response.status_code == 303 and enqueue.await_count == 1
    judgments = (
        await session.scalars(select(SubmissionJudgment).where(SubmissionJudgment.submission_id == submission_id))
    ).all()
    assert {j.status for j in judgments} == {JudgmentStatus.SUPERSEDED, JudgmentStatus.QUEUED}
    assert enqueue.await_args.args[1].judgment_id == next(j.id for j in judgments if j.status == JudgmentStatus.QUEUED)


async def test_post_keeps_the_registered_successor_when_publishing_fails(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue outage after the commit does not undo the request; reconciliation picks the QUEUED row up."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    failed_id = await _judgment_id(session, submission_id)
    calls: list[str] = []
    real_commit = session.commit

    async def tracked_commit() -> None:
        calls.append("commit")
        await real_commit()

    monkeypatch.setattr(session, "commit", tracked_commit)
    enqueue = AsyncMock(side_effect=ConnectionError("valkey down"))
    invalidate = AsyncMock(side_effect=lambda *args: calls.append("invalidate"))
    response = await _post_recovery(
        session,
        running_contest,
        admin_user,
        monkeypatch,
        submission_id,
        {"reason": REASON, "judgment_id": failed_id},
        enqueue=enqueue,
        invalidate=invalidate,
    )
    assert response.status_code == 303 and calls == ["commit", "invalidate"]
    assert "waiting to be processed" in _flash_messages(response)
    queued = (
        await session.scalars(
            select(SubmissionJudgment).where(
                SubmissionJudgment.submission_id == submission_id, SubmissionJudgment.status == JudgmentStatus.QUEUED
            )
        )
    ).all()
    assert len(queued) == 1


@pytest.mark.parametrize("data_kind", ["missing", "stale", "bogus"])
async def test_post_with_missing_or_stale_origin_changes_nothing(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
    data_kind: str,
) -> None:
    """No origin, a superseded origin or an unknown one never substitutes another judgment."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    failed_id = await _judgment_id(session, submission_id)
    data = {"reason": REASON}
    if data_kind == "stale":
        data["judgment_id"] = "00000000-0000-0000-0000-000000000000"
    elif data_kind == "bogus":
        data["judgment_id"] = "not-a-judgment"
    enqueue = AsyncMock()
    response = await _post_recovery(
        session, running_contest, admin_user, monkeypatch, submission_id, data, enqueue=enqueue
    )
    assert response.status_code == 303 and enqueue.await_count == 0
    judgments = (
        await session.scalars(select(SubmissionJudgment).where(SubmissionJudgment.submission_id == submission_id))
    ).all()
    assert [(j.id, j.status) for j in judgments] == [(failed_id, JudgmentStatus.FAILED)]


async def test_post_with_a_buffering_runtime_does_not_claim_delivery(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real runtime without a client buffers the job and returns normally: no "queued" promise is made."""
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, verdict=None
    )
    failed_id = await _judgment_id(session, submission_id)
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:1", healthcheck_interval_s=1)
    invalidate = AsyncMock()
    response = await _post_recovery(
        session,
        running_contest,
        admin_user,
        monkeypatch,
        submission_id,
        {"reason": REASON, "judgment_id": failed_id},
        enqueue=None,
        invalidate=invalidate,
        runtime=runtime,
    )
    assert response.status_code == 303 and not runtime.is_available and runtime.pending_count == 1
    flash_text = _flash_messages(response)
    assert "waiting to be processed" in flash_text and "queued for rejudging" not in flash_text
    assert invalidate.await_count == 1
