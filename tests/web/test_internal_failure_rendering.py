#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Per-case results whose output checker failed internally render without a verdict (#381).

Such a row keeps the contestant's measurements but has no verdict, because the
judge -- not the contestant -- failed. Every page that lists per-case results
must render it instead of crashing on the missing verdict.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from jinja2 import Environment, Template
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import submission_test_results, test_cases
from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_contest_submission_diagnostics import _build_app, _client, _standard_judgment
from tests.web.test_profiling_timing_note import _render as _render_profiling_page
from tests.web.test_solution_test_templates import _contest, _env, _Request
from web.dependencies import ContestContext
from web.models import Contest, Submission, SubmissionJudgment, User


@pytest.mark.asyncio
async def test_the_review_page_lists_an_internal_failure_without_a_verdict(
    session: AsyncSession, running_contest: Contest, team_user: User, admin_user: User
) -> None:
    # The page lists only the active judgment's results, and a FAILED judgment is never
    # active; the table itself must still render such a row whatever the status.
    submission_id, _ = await _standard_judgment(
        session, running_contest, team_user, status=JudgmentStatus.DONE, verdict=Verdict.WA
    )
    judgment_id = await session.scalar(
        select(SubmissionJudgment.id).where(SubmissionJudgment.submission_id == submission_id)
    )
    problem_id = await session.scalar(select(Submission.problem_id).where(Submission.id == submission_id))
    case_id = await session.scalar(select(test_cases.c.id).where(test_cases.c.problem_id == problem_id).limit(1))
    await session.execute(
        insert(submission_test_results).values(
            id=str(uuid.uuid4()),
            judgment_id=judgment_id,
            test_case_id=case_id,
            test_case_ordinal=1,
            verdict=None,
            internal_failure=True,
            wall_time_ms=17,
            created_at=datetime.now(UTC),
        )
    )
    await session.commit()
    # The seed left the judgment in the identity map with an empty result list.
    # The seed left the judgment in the identity map with an empty result list.
    judgment = await session.get(SubmissionJudgment, judgment_id)
    await session.refresh(judgment, ["test_results"])
    app = _build_app(session, ContestContext(contest=running_contest, session=session, actor=admin_user))

    async with _client(app) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/submissions/{submission_id}/review")

    assert page.status_code == 200, page.text
    assert "Internal failure" in page.text


def test_the_solution_test_table_lists_an_internal_failure() -> None:
    case = SimpleNamespace(
        id="case-1",
        ordinal=1,
        attempt_number=None,
        verdict=None,
        internal_failure=True,
        wall_time_ms=12,
        memory_kb=2048,
        exit_code=0,
        exit_signal=None,
        input_excerpt="in",
        expected_output_excerpt="",
        stdout_excerpt="out",
        stderr_excerpt=None,
        transcript=None,
        test_case_deleted=False,
    )
    run = SimpleNamespace(
        id="run-1",
        is_terminal=True,
        status=SimpleNamespace(value="failed"),
        verdict=None,
        finished_at=None,
        max_wall_time_ms=12,
        max_memory_kb=2048,
        error_message="The output checker failed twice without a clean exit.",
        compile_log=None,
        case_results=[case],
    )

    markup = (
        _env()
        .get_template("contest/_solution_test_status.html")
        .render(request=_Request(), contest=_contest(), run=run)
    )

    assert "Internal failure" in markup


def test_the_profiling_table_lists_an_internal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import tests.web.test_profiling_timing_note as profiling_note

    run = SimpleNamespace(
        case_results=[
            SimpleNamespace(
                ordinal=1,
                verdict=None,
                internal_failure=True,
                total_wall_time_ms=5,
                peak_memory_kb=100,
                peak_output_bytes=3,
                peak_pids=1,
            )
        ],
        status=SimpleNamespace(value="failed"),
        error_message="Internal profiling failure on test case 1",
        compile_log=None,
        created_at=datetime(2026, 11, 22, tzinfo=UTC),
        language=SimpleNamespace(name="Python 3"),
        safety_factor=1.5,
    )
    original = profiling_note.Environment.get_template

    def get_template(self: Environment, name: str, *args: Any, **kwargs: Any) -> Template:
        """Return the template with ``latest_profiling_run`` injected into every render."""
        template = original(self, name, *args, **kwargs)
        render = template.render

        def render_with_run(*render_args: Any, **context: Any) -> str:
            return render(*render_args, **{**context, "latest_profiling_run": run})

        template.render = render_with_run  # type: ignore[method-assign]
        return template

    monkeypatch.setattr(profiling_note.Environment, "get_template", get_template)

    markup = _render_profiling_page(cap_seconds=10.0, repetitions=3)

    assert "Internal failure" in markup
