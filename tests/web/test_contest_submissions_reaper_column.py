#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reaper requeue column of the Contest runs list (#348)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi_flash import setup_flash
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from shared.db_schema import submission_judgments
from shared.enumerations import VERDICT_BADGE_CLASSES, VERDICT_LABELS, JudgmentStatus, Verdict
from tests.interactive_diagnostics_seeds import insert_dispatch, make_interactive_contest_judgment
from tests.web._web_templates import web_templates
from web.dependencies import ContestContext, get_contest_context
from web.models.contest import Contest
from web.models.submission import Submission, SubmissionJudgment
from web.models.users import UberAdmin, User
from web.routes import contest_submissions_helpers
from web.routes.contest_submissions_listing import router as submissions_router
from web.services.assorted_utils import contest_verdict_badge_class, format_site_identity
from web.services.user_read_rate_limit import web_user_read_rate_limit
from web.template_globals import register_template_globals

pytestmark = pytest.mark.asyncio

OWNER = "submission_judgment_id"
FOOTER = "counts only the times the reaper recovered the shown judgment"
_ROOT = Path(__file__).resolve().parents[2]
_STUB_ROUTES = (
    ("/login", "login_get"),
    ("/logout", "logout"),
    ("/profile", "profile_get"),
    ("/uberadmin", "uberadmin_dashboard"),
    ("/c/{slug}", "contest_dashboard"),
    ("/c/{slug}/clock", "contest_clock"),
    ("/c/{slug}/problems", "contest_problems"),
    ("/c/{slug}/clarifications", "contest_clarifications"),
    ("/c/{slug}/score", "contest_score"),
    ("/c/{slug}/tasks", "contest_tasks"),
    ("/c/{slug}/problems/{problem_label}", "contest_problem_detail"),
    ("/c/{slug}/submissions/events", "contest_submissions_events"),
    ("/c/{slug}/submissions/submit", "contest_submissions_submit"),
    ("/c/{slug}/submissions/{submission_id}/review", "submission_review"),
    ("/c/{slug}/submissions/{submission_id}/acquire", "submission_acquire_review"),
    ("/c/{slug}/submissions/{submission_id}/release", "submission_release_review"),
    ("/c/{slug}/submissions/{submission_id}/source", "submission_source_download"),
)


class _NoLocks:
    """Valkey stand-in with no review locks held."""

    is_available = True

    async def mget(self, keys: list[str]) -> list[None]:
        return [None] * len(keys)


def _build_app(session: AsyncSession, ctx: ContestContext) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")
    templates = web_templates()
    templates.env.globals["app_version"] = "test"
    register_template_globals(templates)
    templates.env.globals.update(
        Verdict=Verdict,
        JudgmentStatus=JudgmentStatus,
        verdict_labels=VERDICT_LABELS,
        verdict_badge_classes=VERDICT_BADGE_CLASSES,
        contest_verdict_badge_class=contest_verdict_badge_class,
        contest_minutes=lambda seconds: None if seconds is None else seconds // 60,
        format_site_identity=format_site_identity,
        judgmentstatus_labels={status.value: status.value for status in JudgmentStatus},
        judgmentstatus_badge_classes={status.value: "bg-secondary" for status in JudgmentStatus},
    )
    setup_flash(templates)
    app.state.templates = templates
    app.state.db_session = async_sessionmaker(session.bind, expire_on_commit=False)
    app.state.valkey_runtime = _NoLocks()
    for path, directory, name in (
        ("/static/vendor", _ROOT / "shared/static/vendor", "static_vendor"),
        ("/static/css", _ROOT / "web/static/css", "static_css"),
        ("/static/js", _ROOT / "web/static/js", "static_js"),
        ("/static/img", _ROOT / "web/static/img", "static_img"),
        ("/static/shared-js", _ROOT / "shared/static/js", "static_shared_js"),
        ("/static/shared-css", _ROOT / "shared/static/css", "static_shared_css"),
    ):
        app.mount(path, StaticFiles(directory=directory), name=name)
    app.include_router(submissions_router)

    async def _stub() -> dict[str, str]:
        return {"ok": "ok"}

    for path, name in _STUB_ROUTES:
        app.add_api_route(path, _stub, name=name)

    async def _override_ctx() -> ContestContext:
        return ctx

    async def _no_rate_limit() -> None:
        return None

    app.dependency_overrides[get_contest_context] = _override_ctx
    app.dependency_overrides[web_user_read_rate_limit] = _no_rate_limit
    return app


async def _seed(session: AsyncSession, contest: Contest, team: User) -> dict[str, str]:
    """Seed three runs: requeued twice, still running, and without history."""
    ids: dict[str, str] = {}
    _sub, ids["twice"] = await make_interactive_contest_judgment(session, contest, team, final_verdict=Verdict.WA)
    for count, state in ((0, "abandoned"), (1, "abandoned"), (2, "completed")):
        await insert_dispatch(
            session,
            owner_column=OWNER,
            owner_id=ids["twice"],
            state=state,
            requeue_count=count,
            started_offset_s=100 * count,
            duration_s=None if state == "abandoned" else 10.0,
        )
    _sub, ids["running"] = await make_interactive_contest_judgment(
        session, contest, team, status=JudgmentStatus.JUDGING, final_verdict=None
    )
    await insert_dispatch(
        session, owner_column=OWNER, owner_id=ids["running"], state="active", requeue_count=0, duration_s=None
    )
    _sub, ids["legacy"] = await make_interactive_contest_judgment(session, contest, team)
    await session.execute(
        update(submission_judgments).where(submission_judgments.c.id == ids["twice"]).values(final_verdict="WA")
    )
    await session.commit()
    return ids


def _cell_texts(html: str) -> set[str]:
    cells = re.findall(r'<td class="text-center">\s*((?:<span[^>]*>[^<]*</span>\s*)+)</td>', html)
    return {re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip() for cell in cells}


async def _get(app: FastAPI, slug: str, path: str = "/list", **params: str) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get(f"/c/{slug}/submissions{path}", params=params)


async def test_staff_see_the_column_on_the_page_and_the_partial(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    uberadmin: UberAdmin,
    admin_user: User,
    judge_user: User,
) -> None:
    await _seed(session, running_contest, team_user)

    for actor in (uberadmin, admin_user, judge_user):
        app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=actor))
        for path in ("/", "/list"):
            response = await _get(app, running_contest.login_slug, path)

            assert response.status_code == 200, (actor.role, path, response.text)
            assert ">Reaper</span>" in response.text
            assert FOOTER in response.text
            assert "operational retries" not in response.text
            assert {"2", "0 provisional", "Not available"} <= _cell_texts(response.text)


async def test_teams_never_get_the_column_nor_the_query(
    session: AsyncSession, running_contest: Contest, team_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(session, running_contest, team_user)
    calls: list[Any] = []

    async def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(contest_submissions_helpers, "load_reaper_requeue_counts", _spy)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=team_user))

    for path in ("/", "/list"):
        response = await _get(app, running_contest.login_slug, path)

        assert response.status_code == 200, response.text
        assert ">Reaper</span>" not in response.text
        assert FOOTER not in response.text
        assert "Not available" not in response.text
    assert calls == []


async def test_filters_and_sorting_still_apply(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    ids = await _seed(session, running_contest, team_user)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))

    only_wa = await _get(app, running_contest.login_slug, filter_final_verdict="WA")
    by_problem = await _get(app, running_contest.login_slug, sort_by="problem_asc")

    assert only_wa.status_code == 200, only_wa.text
    assert _cell_texts(only_wa.text) & {"2", "0 provisional", "Not available"} == {"2"}
    assert by_problem.status_code == 200
    assert by_problem.text.count(">Reaper</span>") == 1
    assert len(ids) == 3


async def test_the_newest_judgment_is_the_one_counted(
    session: AsyncSession, running_contest: Contest, team_user: User, judge_user: User
) -> None:
    """A rejudge's newest judgment without history reads "Not available", not the older count."""
    submission_id, old = await make_interactive_contest_judgment(session, running_contest, team_user)
    await insert_dispatch(session, owner_column=OWNER, owner_id=old, state="completed", requeue_count=3)
    submission = await session.get(Submission, submission_id)
    assert submission is not None
    old_row = await session.get(SubmissionJudgment, old)
    assert old_row is not None
    old_row.status = JudgmentStatus.SUPERSEDED
    newest = SubmissionJudgment(
        submission_id=submission_id,
        status=JudgmentStatus.DONE,
        final_verdict=Verdict.AC,
        autojudge_verdict=Verdict.AC,
        created_at=old_row.created_at + timedelta(seconds=60),
    )
    session.add(newest)
    await session.commit()
    # Reload both judgments from the database, as a request does, so their timestamps compare alike.
    for judgment in (old_row, newest):
        await session.refresh(judgment)
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))

    response = await _get(app, running_contest.login_slug)

    assert _cell_texts(response.text) & {"3", "Not available"} == {"Not available"}
