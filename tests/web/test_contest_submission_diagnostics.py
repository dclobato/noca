#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Interactive diagnostics on the Contest submission review page (#340)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi_flash import setup_flash
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from shared.db_schema import judge_case_attempts, submission_interactive_attempts
from shared.enumerations import (
    VERDICT_BADGE_CLASSES,
    VERDICT_LABELS,
    JudgmentStatus,
    ProblemValidatorType,
    Verdict,
)
from shared.signal_names import describe_signal, signal_name
from tests.interactive_diagnostics_seeds import insert_cases, insert_dispatch, make_interactive_contest_judgment
from tests.web._web_templates import web_templates
from web.dependencies import ContestContext, get_contest_context
from web.models.contest import Contest
from web.models.submission import SubmissionJudgment
from web.models.users import UberAdmin, User
from web.routes.contest_submissions import router as submissions_router
from web.routes.contest_submissions_diagnostics import router as diagnostics_router
from web.routes.contest_submissions_files import router as files_router
from web.routes.contest_submissions_review import router as review_router
from web.routes.session import router as session_router
from web.services.assorted_utils import contest_verdict_badge_class
from web.template_globals import register_template_globals

pytestmark = pytest.mark.asyncio

OWNER = "submission_judgment_id"
_ROOT = Path(__file__).resolve().parents[2]


def _build_app(session: AsyncSession, ctx: ContestContext) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")
    templates = web_templates()
    templates.env.globals["app_version"] = "test"
    register_template_globals(templates)
    templates.env.globals.update(
        contest_minutes=lambda seconds: None if seconds is None else seconds // 60,
        Verdict=Verdict,
        JudgmentStatus=JudgmentStatus,
        verdict_labels=VERDICT_LABELS,
        verdict_badge_classes=VERDICT_BADGE_CLASSES,
        describe_signal=describe_signal,
        signal_name=signal_name,
        contest_verdict_badge_class=contest_verdict_badge_class,
        judgmentstatus_labels={status.value: status.value for status in JudgmentStatus},
        judgmentstatus_badge_classes={status.value: "bg-secondary" for status in JudgmentStatus},
    )
    setup_flash(templates)
    app.state.templates = templates
    app.state.db_session = async_sessionmaker(session.bind, expire_on_commit=False)
    app.state.valkey_runtime = SimpleNamespace(is_available=False)
    for path, directory, name in (
        ("/static/vendor", _ROOT / "shared/static/vendor", "static_vendor"),
        ("/static/css", _ROOT / "web/static/css", "static_css"),
        ("/static/js", _ROOT / "web/static/js", "static_js"),
        ("/static/img", _ROOT / "web/static/img", "static_img"),
        ("/static/shared-js", _ROOT / "shared/static/js", "static_shared_js"),
        ("/static/shared-css", _ROOT / "shared/static/css", "static_shared_css"),
    ):
        app.mount(path, StaticFiles(directory=directory), name=name)

    @app.get("/login", name="login_get")
    @app.get("/logout", name="logout")
    @app.get("/profile", name="profile_get")
    @app.get("/uberadmin", name="uberadmin_dashboard")
    async def _stub() -> dict[str, str]:
        return {"ok": "ok"}

    @app.get("/c/{slug}", name="contest_dashboard")
    @app.get("/c/{slug}/clock", name="contest_clock")
    @app.get("/c/{slug}/problems", name="contest_problems")
    @app.get("/c/{slug}/clarifications", name="contest_clarifications")
    @app.get("/c/{slug}/score", name="contest_score")
    @app.get("/c/{slug}/tasks", name="contest_tasks")
    @app.get("/c/{slug}/submissions", name="contest_submissions")
    async def _contest_stub(slug: str) -> dict[str, str]:
        return {"slug": slug}

    @app.get("/c/{slug}/problems/{problem_label}", name="contest_problem_detail")
    async def _problem_stub(slug: str, problem_label: str) -> dict[str, str]:
        return {"slug": slug}

    @app.post("/c/{slug}/submissions/{submission_id}/override", name="submission_override_post")
    async def _override_stub(slug: str, submission_id: str) -> dict[str, str]:
        return {"slug": slug}

    for router in (session_router, submissions_router, review_router, files_router, diagnostics_router):
        app.include_router(router)

    async def _override_ctx() -> ContestContext:
        return ctx

    app.dependency_overrides[get_contest_context] = _override_ctx
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def _recovered_judgment(
    session: AsyncSession,
    contest: Contest,
    team: User,
    *,
    status: JudgmentStatus = JudgmentStatus.DONE,
    verdict: Verdict | None = Verdict.AC,
    cases: int = 3,
) -> tuple[str, str, str, str]:
    """Seed an abandoned and a completed dispatch; return submission, judgment, and both dispatch ids."""
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session, contest, team, status=status, final_verdict=verdict, cases=cases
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
    return submission_id, judgment_id, first, second


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (JudgmentStatus.DONE, Verdict.AC),
        (JudgmentStatus.DONE, Verdict.WA),
        (JudgmentStatus.DONE, Verdict.TLE),
        (JudgmentStatus.FAILED, None),
    ],
)
async def test_staff_see_the_history_after_any_outcome(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    judge_user: User,
    status: JudgmentStatus,
    verdict: Verdict | None,
) -> None:
    submission_id, _judgment, _first, second = await _recovered_judgment(
        session, running_contest, team_user, status=status, verdict=verdict
    )
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        page = await client.get(f"{base}/review")
        summary = await client.get(f"{base}/diagnostics/summary")
        cases = await client.get(f"{base}/diagnostics/dispatches/{second}/cases")

    assert page.status_code == 200, page.text
    assert "Judgment diagnostics" in page.text
    assert "Dispatch 2" in page.text and "Dispatch 1" in page.text
    assert "98.583 s" in page.text
    assert "Unknown — the end was never observed" in page.text
    assert "reaper requeue" in page.text
    assert "1488 ms" in page.text
    assert " UTC" in page.text
    assert "htmx.min.js" in page.text
    assert summary.status_code == 200 and "Judgment diagnostics" in summary.text
    assert cases.status_code == 200
    assert "Case duration (ms)" in cases.text and "Contestant wall time (ms)" in cases.text


async def test_teams_are_refused_on_the_page_and_on_both_fragments(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    submission_id, _judgment, _first, second = await _recovered_judgment(session, running_contest, team_user)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=team_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        responses = [
            await client.get(f"{base}/review"),
            await client.get(f"{base}/diagnostics/summary"),
            await client.get(f"{base}/diagnostics/dispatches/{second}/cases"),
        ]

    assert [response.status_code for response in responses] == [403, 403, 403]
    assert all("Judgment diagnostics" not in response.text for response in responses)


async def test_admins_and_uberadmins_see_the_fragments(
    session: AsyncSession, running_contest: Contest, team_user: User, admin_user: User, uberadmin: UberAdmin
) -> None:
    submission_id, _judgment, _first, second = await _recovered_judgment(session, running_contest, team_user)
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    for actor in (admin_user, uberadmin):
        app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=actor))
        async with _client(app) as client:
            assert (await client.get(f"{base}/diagnostics/dispatches/{second}/cases")).status_code == 200


async def test_a_dispatch_of_another_judgment_is_not_found(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    submission_id, judgment_id, _first, _second = await _recovered_judgment(session, running_contest, team_user)
    other_submission, _other_judgment, _o1, other_dispatch = await _recovered_judgment(
        session, running_contest, team_user
    )
    # A rejudge supersedes the judgment that owned this dispatch.
    superseded = await session.get(SubmissionJudgment, judgment_id)
    assert superseded is not None
    superseded_dispatch = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="completed", end_reason="verdict"
    )
    superseded.status = JudgmentStatus.SUPERSEDED
    session.add(SubmissionJudgment(submission_id=submission_id, status=JudgmentStatus.QUEUED))
    await session.commit()
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    base = f"/c/{running_contest.login_slug}/submissions"

    async with _client(app) as client:
        foreign = await client.get(f"{base}/{submission_id}/diagnostics/dispatches/{other_dispatch}/cases")
        stale = await client.get(f"{base}/{submission_id}/diagnostics/dispatches/{superseded_dispatch}/cases")
        own = await client.get(f"{base}/{other_submission}/diagnostics/dispatches/{other_dispatch}/cases")

    assert (foreign.status_code, stale.status_code, own.status_code) == (404, 404, 200)


async def test_a_submission_of_another_contest_is_not_found(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    team_user: User,
    judge_user: User,
) -> None:
    submission_id, _judgment, _first, second = await _recovered_judgment(session, running_contest, team_user)
    app = _build_app(session, ContestContext(contest=stopped_contest, session=session, actor=judge_user))

    async with _client(app) as client:
        response = await client.get(
            f"/c/{stopped_contest.login_slug}/submissions/{submission_id}/diagnostics/dispatches/{second}/cases"
        )

    assert response.status_code == 404


async def test_a_legacy_judgment_says_the_history_was_not_recorded(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    submission_id, _judgment = await make_interactive_contest_judgment(session, running_contest, team_user)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))

    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")

    assert page.status_code == 200
    assert "Diagnostics history is not available for this judgment" in page.text
    assert "Last execution (started → finished)" in page.text
    assert "100.000 s" in page.text
    assert "Not available" in page.text


async def test_the_case_pager_swaps_only_the_panel(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    submission_id, _judgment, _first, second = await _recovered_judgment(session, running_contest, team_user, cases=60)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    url = f"/c/{running_contest.login_slug}/submissions/{submission_id}/diagnostics/dispatches/{second}/cases"

    async with _client(app) as client:
        first_page = await client.get(url)
        second_page = await client.get(f"{url}?page=2")

    assert "Case attempts 1–50 of 60" in first_page.text
    assert f'hx-get="http://testserver{url}?page=2"' in first_page.text
    assert f'hx-target="#diagnostics-cases-{second}"' in first_page.text
    assert "Case attempts 51–60 of 60" in second_page.text


async def test_a_case_retry_is_told_apart_from_a_new_dispatch(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, final_verdict=None
    )
    dispatch_id = await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="interrupted", end_reason="validator_failure"
    )
    await insert_cases(session, dispatch_id, [(1, 1, None), (1, 2, None)], crash_reason="SIGNAL")
    await session.commit()
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        page = await client.get(f"{base}/review")
        cases = await client.get(f"{base}/diagnostics/dispatches/{dispatch_id}/cases")

    assert "Dispatches" in page.text and "Dispatch 1" in page.text
    assert "(validator failure)" in page.text
    assert "Internal failure: SIGNAL" in cases.text
    assert "(retry after validator failure)" in cases.text
    assert "Not available" in cases.text


async def test_a_successor_that_ended_before_its_interactive_flow_gets_no_borrowed_measures(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    """Review F1: the older active dispatch must not read as running or as the result."""
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session, running_contest, team_user, status=JudgmentStatus.FAILED, final_verdict=None
    )
    await insert_dispatch(session, owner_column=OWNER, owner_id=judgment_id, state="active", duration_s=None)
    judgment = await session.get(SubmissionJudgment, judgment_id)
    assert judgment is not None
    judgment.attempt_token = "worker-test:successor-b"
    await session.commit()
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))

    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")

    assert page.status_code == 200
    assert "The current attempt has no recorded dispatch" in page.text
    assert "produced the result" not in page.text
    assert "so far" not in page.text
    assert "a later attempt took over the judgment" in page.text


async def test_refresh_never_claims_the_page_shows_the_conversation_retained_now(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    """Review F2: the page keeps the conversation it loaded; Refresh must say so."""
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session, running_contest, team_user, status=JudgmentStatus.JUDGING, final_verdict=None
    )
    await insert_dispatch(
        session, owner_column=OWNER, owner_id=judgment_id, state="active", duration_s=None, current=True
    )
    await session.execute(
        submission_interactive_attempts.insert().values(
            judgment_id=judgment_id,
            attempt_number=1,
            test_case_ordinal=1,
            transcript={"lines": [{"dir": "user", "line": "OLD_CASE_ONE"}], "truncated": False},
        )
    )
    await session.commit()
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        page = await client.get(f"{base}/review")
        await session.execute(
            update(submission_interactive_attempts)
            .where(submission_interactive_attempts.c.judgment_id == judgment_id)
            .values(test_case_ordinal=2, transcript={"lines": [{"dir": "user", "line": "NEW_CASE_TWO"}]})
        )
        await session.commit()
        refreshed = await client.get(f"{base}/diagnostics/summary")

    assert "OLD_CASE_ONE" in page.text and "It is shown below." in page.text
    assert "case 2," in refreshed.text
    assert "It is shown below." not in refreshed.text
    assert "Reload the page to see the conversation retained now." in refreshed.text


# ---------------------------------------------------------------------------
# Standard judge (#347)
# ---------------------------------------------------------------------------


async def _standard_judgment(
    session: AsyncSession, contest: Contest, team: User, *, status: JudgmentStatus, verdict: Verdict | None
) -> tuple[str, str]:
    """Seed a standard problem's judgment with one dispatch and its case rows."""
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session,
        contest,
        team,
        status=status,
        final_verdict=verdict,
        cases=2,
        validator_type=ProblemValidatorType.STANDARD,
    )
    failed = status == JudgmentStatus.FAILED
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
        [(1, 1, None), (1, 2, None)] if failed else [(1, 1, Verdict.AC), (2, 1, verdict)],
        standard=True,
        failure_reason="isolate_runtime",
    )
    if failed:
        await session.execute(
            update(judge_case_attempts)
            .where(judge_case_attempts.c.dispatch_id == dispatch_id, judge_case_attempts.c.attempt_number == 2)
            .values(failure_reason="internal_error")
        )
    await session.commit()
    return submission_id, dispatch_id


@pytest.mark.parametrize(
    ("status", "verdict"),
    [(JudgmentStatus.DONE, Verdict.WA), (JudgmentStatus.FAILED, None)],
)
async def test_staff_see_a_standard_judgment_on_the_full_review_page(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    judge_user: User,
    status: JudgmentStatus,
    verdict: Verdict | None,
) -> None:
    submission_id, dispatch_id = await _standard_judgment(
        session, running_contest, team_user, status=status, verdict=verdict
    )
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        page = await client.get(f"{base}/review")
        cases = await client.get(f"{base}/diagnostics/dispatches/{dispatch_id}/cases")

    assert page.status_code == 200, page.text
    assert "Judgment diagnostics" in page.text
    assert "standard judge" in page.text
    assert "Program runs" in page.text  # the standard reading guide
    # No conversation exists in the standard judge, so none is announced.
    assert "keeps the conversation of one case only" not in page.text
    assert "PROBLEM_TIME_LIMIT" not in page.text
    assert cases.status_code == 200
    assert "Not applicable" in cases.text
    if status == JudgmentStatus.FAILED:
        assert "judge failed" in page.text
        assert "Recoverable sandbox failure" in cases.text
        assert "Internal judge error" in cases.text
        assert "retry after internal sandbox failure" in cases.text
        assert "Stopped at case 1: internal judge error." in page.text
    else:
        assert "Stopped at case 2." in page.text


async def test_teams_never_see_a_standard_judgment_history(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    submission_id, dispatch_id = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.DONE, verdict=Verdict.AC
    )
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=team_user))
    base = f"/c/{running_contest.login_slug}/submissions/{submission_id}"

    async with _client(app) as client:
        summary = await client.get(f"{base}/diagnostics/summary")
        cases = await client.get(f"{base}/diagnostics/dispatches/{dispatch_id}/cases")

    assert summary.status_code == 403
    assert cases.status_code == 403
