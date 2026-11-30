#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Checker attempts on the staff pages where authors debug a checker (#15).

A solution test and a profiling run keep their last checked case's checker
attempts, like a judgment. The solution-test page shows them under that case;
the profiling page under its case table, flagging attempts left over from an
earlier case.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import solution_test_output_checker_attempts
from shared.enumerations import JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.checker_attempt_view import CheckerAttemptView
from tests.checker_attempt_seeds import checker_attempt_row
from tests.web.test_contest_solution_tests_route import _build_app as _build_solution_test_app
from tests.web.test_contest_solution_tests_route import _make_language
from tests.web.test_profiling_timing_note import _language
from tests.web.test_profiling_timing_note import _Request as _ProfilingRequest
from tests.web.test_solution_test_templates import _contest, _env, _Request
from web.dependencies import ContestContext
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.models.solution_test import SolutionTestCaseResult, SolutionTestRun
from web.models.users import User


def _attempt(ordinal: int, **overrides: Any) -> CheckerAttemptView:
    """Build a clean WA attempt of case ``ordinal``, with ``overrides``."""
    values: dict[str, Any] = {
        "test_case_ordinal": ordinal,
        "attempt_number": 1,
        "exit_code": 1,
        "exit_signal": None,
        "wall_time_ms": 4,
        "memory_kb": 1024,
        "stdout_bytes": 9,
        "stdout_excerpt": "bad pair",
        "stdout_truncated": False,
        "stderr_excerpt": "",
        "checker_verdict": "WA",
        "failure_reason": None,
    }
    return CheckerAttemptView(**(values | overrides))


def _case(ordinal: int, verdict: Verdict) -> SimpleNamespace:
    """A solution-test case result as the status partial reads it."""
    return SimpleNamespace(
        id=f"case-{ordinal}",
        ordinal=ordinal,
        attempt_number=None,
        verdict=verdict,
        internal_failure=False,
        wall_time_ms=3,
        memory_kb=1024,
        exit_code=0,
        exit_signal=None,
        input_excerpt="in",
        expected_output_excerpt="",
        stdout_excerpt="out",
        stderr_excerpt=None,
        validator_stderr_excerpt=None,
        transcript=None,
        test_case_deleted=False,
    )


def test_a_solution_test_shows_checker_attempts_under_their_case() -> None:
    """Case 2's attempt renders on case 2's card only, escaped."""
    run = SimpleNamespace(
        id="run-1",
        is_terminal=True,
        status=SimpleNamespace(value="done"),
        verdict=Verdict.WA,
        finished_at=None,
        max_wall_time_ms=3,
        max_memory_kb=1024,
        error_message=None,
        compile_log=None,
        case_results=[_case(1, Verdict.AC), _case(2, Verdict.WA)],
    )

    markup = (
        _env()
        .get_template("contest/_solution_test_status.html")
        .render(
            request=_Request(),
            contest=_contest(),
            run=run,
            checker_attempts=[_attempt(2, stderr_excerpt="<b>trace</b>")],
        )
    )

    # Split the markup into the two case cards: attempts belong to case 2's card only.
    before_first, rest = markup.split('id="solution-test-case-details-case-1"', 1)
    first_card, second_card = rest.split('id="solution-test-case-details-case-2"', 1)
    assert "Output checker attempts" not in before_first + first_card
    assert second_card.count("Output checker attempts") == 1
    assert "Test case 2 — attempt 1" in second_card
    assert "Clean exit, verdict WA" in second_card
    assert "bad pair" in second_card and "bad pair" not in first_card
    assert "&lt;b&gt;trace&lt;/b&gt;" in second_card and "<b>trace</b>" not in markup


def test_a_solution_test_without_attempts_renders_as_before() -> None:
    """A standard problem's run gets no checker section."""
    run = SimpleNamespace(
        id="run-1",
        is_terminal=True,
        status=SimpleNamespace(value="done"),
        verdict=Verdict.AC,
        finished_at=None,
        max_wall_time_ms=3,
        max_memory_kb=1024,
        error_message=None,
        compile_log=None,
        case_results=[_case(1, Verdict.AC)],
    )

    markup = (
        _env()
        .get_template("contest/_solution_test_status.html")
        .render(request=_Request(), contest=_contest(), run=run)
    )

    assert "Output checker attempts" not in markup


def test_the_profiling_page_flags_attempts_left_over_from_an_earlier_case() -> None:
    """A TLE on case 2 leaves case 1's attempt; staff see it, labelled as case 1's."""
    run = SimpleNamespace(
        case_results=[
            SimpleNamespace(
                ordinal=ordinal,
                verdict=verdict,
                internal_failure=False,
                total_wall_time_ms=5,
                peak_memory_kb=100,
                peak_output_bytes=3,
                peak_pids=1,
            )
            for ordinal, verdict in ((1, Verdict.AC), (2, Verdict.TLE))
        ],
        status=SimpleNamespace(value="done"),
        error_message=None,
        compile_log=None,
        created_at=datetime(2026, 11, 24, tzinfo=UTC),
        language=SimpleNamespace(name="Python 3"),
        safety_factor=1.5,
    )

    markup = (
        _env()
        .get_template("admin/problems/profiling_limits.html")
        .render(
            request=_ProfilingRequest(),
            contest=type("_Contest", (), {"login_slug": "slug"})(),
            problem=type("_Problem", (), {"id": "problem-1"})(),
            languages=[_language("python3", "Python 3", 3)],
            limits_map={},
            form_data={},
            is_edit_allowed=True,
            is_limits_edit_allowed=True,
            active_profiling_run=None,
            latest_profiling_run=run,
            profiling_selected_language_id="python3",
            profiling_computed_limits_map={},
            profiling_cap_seconds=10.0,
            profiling_selected_repetitions=3,
            profiling_checker_attempts=[_attempt(1, checker_verdict="AC", exit_code=0, stdout_excerpt="fine")],
            profiling_checker_stopping_ordinal=2,
        )
    )

    assert "Output checker attempts" in markup
    assert "Test case 1 — attempt 1" in markup
    assert "Left over from test case 1" in markup


@pytest.mark.asyncio
async def test_the_solution_test_route_loads_the_runs_checker_attempts(
    session: AsyncSession, running_contest: Contest, judge_user: User
) -> None:
    """The status poll of a finished checker run carries its attempts to the page."""
    language = await _make_language(session, running_contest)
    problem = Problem(
        contest_id=running_contest.id,
        title="Any Divisor",
        ordinal=1,
        color="#00aa00",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    session.add(ProblemTestCase(problem_id=problem.id, ordinal=1, is_sample=False, input_size_bytes=2))
    run = SolutionTestRun(
        problem_id=problem.id,
        language_id=language.id,
        source_code="print(1)",
        source_hash="0" * 64,
        source_size_bytes=8,
        status=JudgmentStatus.DONE,
        verdict=Verdict.WA,
        triggered_by_user_id=judge_user.id,
        triggered_by_label=judge_user.username,
        finished_at=datetime.now(UTC),
    )
    session.add(run)
    await session.flush()
    session.add(SolutionTestCaseResult(solution_test_run_id=run.id, ordinal=1, verdict=Verdict.WA))
    await session.execute(
        insert(solution_test_output_checker_attempts).values(
            checker_attempt_row("solution_test_run_id", run.id, ordinal=1, stdout="pair 3 4 is not an edge")
        )
    )
    await session.commit()
    app = _build_solution_test_app(session, ContestContext(contest=running_contest, session=session, actor=judge_user))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/c/{running_contest.login_slug}/solution-tests/{run.id}/status")

    assert response.status_code == 200, response.text
    assert "Output checker attempts" in response.text
    assert "pair 3 4 is not an edge" in response.text


@pytest.mark.asyncio
async def test_the_limits_page_loads_the_latest_runs_checker_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only an output-checker problem's latest run is read, with its stopping case."""
    import web.routes.contest_admin_problem_limits_helpers as helpers

    calls: list[tuple[str, str]] = []

    async def _load(_session: object, table: Any, owner_column: str, owner_id: str) -> list[CheckerAttemptView]:
        calls.append((table.name, owner_id))
        return [_attempt(1, checker_verdict="AC", exit_code=0)]

    monkeypatch.setattr(helpers, "load_checker_attempts", _load)
    ctx = cast(Any, SimpleNamespace(session=None))
    run = cast(
        Any,
        SimpleNamespace(
            id="run-9",
            case_results=[
                SimpleNamespace(ordinal=1, verdict=Verdict.AC),
                SimpleNamespace(ordinal=2, verdict=Verdict.TLE),
            ],
        ),
    )
    checker = cast(Any, SimpleNamespace(validator_type=ProblemValidatorType.OUTPUT_CHECKER))
    standard = cast(Any, SimpleNamespace(validator_type=ProblemValidatorType.STANDARD))

    context = await helpers._profiling_checker_context(ctx, checker, run)

    assert calls == [("profiling_output_checker_attempts", "run-9")]
    assert context["profiling_checker_stopping_ordinal"] == 2
    assert await helpers._profiling_checker_context(ctx, standard, run) == {}
    assert await helpers._profiling_checker_context(ctx, checker, None) == {}
