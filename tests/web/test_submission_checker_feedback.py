#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker diagnostics on Contest submissions, per audience (#15).

The submitting team reads only the checker's clean feedback, or a generic
internal-failure notice, and nothing at all while silence withholds the
result. Admins, judges and the UberAdmin read every retained attempt.
"""

from __future__ import annotations

import signal
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import Response
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    submission_judgments,
    submission_output_checker_attempts,
    submission_test_results,
    test_cases,
)
from shared.enumerations import JudgmentStatus, OutputCheckerFailureReason, ProblemValidatorType, Verdict
from shared.services.checker_attempt_view import INTERNAL_JUDGING_FAILURE_MESSAGE
from tests.checker_attempt_seeds import checker_attempt_row
from tests.interactive_diagnostics_seeds import make_interactive_contest_judgment
from tests.web.test_contest_submission_diagnostics import _build_app, _client
from web.dependencies import ContestContext
from web.models import Contest, Submission, SubmissionJudgment, User
from web.models.users import UberAdmin
from web.routes.contest_submissions_checker import router as checker_router
from web.routes.contest_submissions_checker import team_checker_feedback_ids
from web.services.submission_service import list_submissions
from web.services.team_result_visibility import team_submission_views

pytestmark = pytest.mark.asyncio

OUT_SCRIPT = "<script>out()</script>"
ERR_SCRIPT = "<script>err()</script>"


def _assert_both_streams_escaped(text: str) -> None:
    """Both streams render, each as escaped text and never as live markup."""
    for payload in (OUT_SCRIPT, ERR_SCRIPT):
        assert payload not in text
        assert payload.replace("<", "&lt;").replace(">", "&gt;") in text


async def _checker_submission(
    session: AsyncSession,
    contest: Contest,
    team: User,
    *,
    results: list[tuple[int, str | None]],
    attempts: list[dict[str, object]],
    status: JudgmentStatus = JudgmentStatus.DONE,
    final_verdict: Verdict | None = Verdict.WA,
    autojudge_verdict: Verdict | None = None,
    held: bool = False,
    timestamp_seconds: int = 60,
    validator_type: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER,
) -> str:
    """Seed a checker submission with per-case results and checker attempts.

    Args:
        session: Test database session.
        contest: The contest.
        team: The submitting team.
        results: ``(ordinal, verdict)`` of each executed case.
        attempts: Attempt-row overrides; each needs ``ordinal`` and may set
            any :func:`checker_attempt_row` keyword.
        status: The judgment's status.
        final_verdict: The verdict the team sees.
        autojudge_verdict: The automatic verdict; defaults to ``final_verdict``.
        held: Hold the judgment for operator repair.
        timestamp_seconds: The submission's contest time.
        validator_type: The problem's strategy.

    Returns:
        str: The submission id.
    """
    # A DONE judgment must be created with a verdict; the update below sets the real pair.
    seed_verdict = final_verdict if final_verdict is not None else autojudge_verdict
    submission_id, judgment_id = await make_interactive_contest_judgment(
        session, contest, team, status=status, final_verdict=seed_verdict, cases=3, validator_type=validator_type
    )
    submission = await session.get(Submission, submission_id)
    judgment = await session.get(SubmissionJudgment, judgment_id)
    assert submission is not None and judgment is not None
    submission.timestamp_seconds = timestamp_seconds
    # Core, not the ORM: a dirty judgment re-derives its final verdict from human
    # confirmations on flush, which would erase the verdict being seeded.
    await session.execute(
        update(submission_judgments)
        .where(submission_judgments.c.id == judgment_id)
        .values(
            autojudge_verdict=autojudge_verdict if autojudge_verdict is not None else final_verdict,
            final_verdict=final_verdict,
            held_at=datetime.now(UTC) if held else None,
            hold_reason="retry_exhausted" if held else None,
        )
    )
    case_ids = dict(
        (
            await session.execute(
                select(test_cases.c.ordinal, test_cases.c.id).where(test_cases.c.problem_id == submission.problem_id)
            )
        )
        .tuples()
        .all()
    )
    for ordinal, verdict in results:
        await session.execute(
            insert(submission_test_results).values(
                id=str(uuid.uuid4()),
                judgment_id=judgment_id,
                test_case_id=case_ids[ordinal],
                test_case_ordinal=ordinal,
                verdict=verdict,
                internal_failure=verdict is None,
                wall_time_ms=5,
                created_at=datetime.now(UTC),
            )
        )
    for overrides in attempts:
        values = dict(overrides)
        ordinal = int(values.pop("ordinal"))  # type: ignore[call-overload]
        await session.execute(
            insert(submission_output_checker_attempts).values(
                checker_attempt_row("judgment_id", judgment_id, ordinal=ordinal, **values)  # type: ignore[arg-type]
            )
        )
    await session.commit()
    # The seed built these objects in this session, with collections already
    # loaded empty; expire them so the routes load what was just inserted.
    session.expire(submission)
    session.expire(judgment)
    return submission_id


def _app(session: AsyncSession, contest: Contest, actor: User | UberAdmin) -> FastAPI:
    """The review-page harness, plus the team feedback route."""
    app = _build_app(session, ContestContext(contest=contest, session=session, actor=actor))
    app.include_router(checker_router)
    return app


async def _feedback_page(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, submission_id: str
) -> Response:
    """GET the team feedback page as ``actor``."""
    async with _client(_app(session, contest, actor)) as client:
        return await client.get(f"/c/{contest.login_slug}/submissions/{submission_id}/checker-feedback")


async def _review_page(
    session: AsyncSession, contest: Contest, actor: User | UberAdmin, submission_id: str
) -> Response:
    """GET the staff review page as ``actor``."""
    async with _client(_app(session, contest, actor)) as client:
        return await client.get(f"/c/{contest.login_slug}/submissions/{submission_id}/review")


async def _linked_ids(session: AsyncSession, contest: Contest, team: User) -> set[str]:
    """The team's Submissions rows that link to checker feedback."""
    submissions = await list_submissions(session, contest, team)
    views, _ = await team_submission_views(session, contest, submissions)
    return team_checker_feedback_ids(contest, submissions, views)


@pytest.mark.parametrize(
    ("verdict", "results"),
    [
        ("AC", [(1, "AC"), (2, "AC")]),
        ("WA", [(1, "AC"), (2, "WA")]),
        ("PE", [(1, "AC"), (2, "PE")]),
    ],
)
async def test_the_team_reads_its_checkers_clean_feedback(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    verdict: str,
    results: list[tuple[int, str | None]],
) -> None:
    """Stdout is the validation result and stderr the validation errors, also on AC."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        results=results,
        final_verdict=Verdict(verdict),
        attempts=[{"ordinal": 2, "verdict": verdict, "stdout": "Line 3: sum is 7", "stderr": "note: slow path"}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert page.status_code == 200, page.text
    assert "Validation result" in page.text and "Line 3: sum is 7" in page.text
    assert "Validation errors" in page.text and "note: slow path" in page.text
    # Nothing about the run itself: no case, timing or exit data.
    assert "Test case" not in page.text and "Exit code" not in page.text
    assert submission_id in await _linked_ids(session, running_contest, team_user)


async def test_truncated_stdout_is_announced_and_stderr_truncation_is_never_claimed(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Only stdout records truncation; a 16 KiB stderr proves nothing either way."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        results=[(1, "WA")],
        attempts=[{"ordinal": 1, "stdout": "x" * 64, "stderr": "y" * 64, "truncated": True}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "Only the first 256 KiB of the validation result was kept." in page.text
    assert "16 KiB" not in page.text
    # The stderr excerpt is shown, with no truncation notice of its own.
    assert "Validation errors" in page.text
    assert page.text.count("Only the first") == 1


@pytest.mark.parametrize(
    ("status", "held", "reason"),
    [
        (JudgmentStatus.FAILED, False, OutputCheckerFailureReason.CONTRACT_EXIT),
        (JudgmentStatus.QUEUED, True, OutputCheckerFailureReason.SIGNAL),
        (JudgmentStatus.QUEUED, True, OutputCheckerFailureReason.WATCHDOG),
        (JudgmentStatus.QUEUED, True, OutputCheckerFailureReason.STAGING),
    ],
    ids=["contract-failure", "held-crash", "held-timeout", "held-staging"],
)
async def test_an_internal_checker_failure_reads_as_a_generic_judging_failure(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    status: JudgmentStatus,
    held: bool,
    reason: OutputCheckerFailureReason,
) -> None:
    """The team learns judging failed, never how: no streams, exit data or reason."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        status=status,
        held=held,
        final_verdict=None,
        results=[(1, "AC"), (2, None)],
        attempts=[
            {
                "ordinal": 2,
                "reason": reason,
                "stdout": "secret checker words",
                "stderr": "checker trace",
                "exit_signal": None,
            }
        ],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert page.status_code == 200, page.text
    assert INTERNAL_JUDGING_FAILURE_MESSAGE in page.text
    for detail in ("secret checker words", "checker trace", "Validation result", "exit code", reason.value):
        assert detail not in page.text
    assert submission_id in await _linked_ids(session, running_contest, team_user)


@pytest.mark.parametrize("state", ["clean", "failed", "held"])
async def test_silence_withholds_every_checker_state(
    session: AsyncSession, running_contest: Contest, team_user: User, state: str
) -> None:
    """A post-silence submission shows neither feedback nor failure, and its row has no link."""
    running_contest.stop_answers_after = 10
    clean = state == "clean"
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        timestamp_seconds=20 * 60,
        status={"clean": JudgmentStatus.DONE, "failed": JudgmentStatus.FAILED, "held": JudgmentStatus.QUEUED}[state],
        held=state == "held",
        final_verdict=Verdict.WA if clean else None,
        results=[(1, "WA" if clean else None)],
        attempts=[
            {"ordinal": 1, "stdout": "hidden feedback"}
            if clean
            else {"ordinal": 1, "reason": OutputCheckerFailureReason.CONTRACT_EXIT}
        ],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "No output-checker feedback is available" in page.text
    assert "hidden feedback" not in page.text and INTERNAL_JUDGING_FAILURE_MESSAGE not in page.text
    assert submission_id not in await _linked_ids(session, running_contest, team_user)


async def test_feedback_waits_for_the_judges_confirmation(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Before the judges confirm, the team has no verdict, so no checker feedback either."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        final_verdict=None,
        autojudge_verdict=Verdict.WA,
        results=[(1, "WA")],
        attempts=[{"ordinal": 1, "stdout": "premature feedback"}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "premature feedback" not in page.text
    assert "No output-checker feedback is available" in page.text
    assert submission_id not in await _linked_ids(session, running_contest, team_user)


async def test_feedback_that_contradicts_the_confirmed_verdict_is_hidden(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Judges who set AC over the checker's WA are not contradicted by its message."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        final_verdict=Verdict.AC,
        autojudge_verdict=Verdict.WA,
        results=[(1, "WA")],
        attempts=[{"ordinal": 1, "verdict": "WA", "stdout": "wrong pair"}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "wrong pair" not in page.text
    assert "No output-checker feedback is available" in page.text


async def test_an_earlier_cases_attempts_are_not_the_stopping_cases_feedback(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """After a TLE on case 2, case 1's accepted checker message stays unshown."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        final_verdict=Verdict.TLE,
        results=[(1, "AC"), (2, "TLE")],
        attempts=[{"ordinal": 1, "verdict": "AC", "stdout": "case one is fine"}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "case one is fine" not in page.text


async def test_only_the_submitting_team_may_read_the_feedback(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    another_team_user: User,
    admin_user: User,
    judge_user: User,
) -> None:
    """Another team gets 404; staff use the review page instead (403 here)."""
    submission_id = await _checker_submission(
        session, running_contest, team_user, results=[(1, "WA")], attempts=[{"ordinal": 1, "stdout": "mine"}]
    )

    assert (await _feedback_page(session, running_contest, another_team_user, submission_id)).status_code == 404
    assert (await _feedback_page(session, running_contest, admin_user, submission_id)).status_code == 403
    assert (await _feedback_page(session, running_contest, judge_user, submission_id)).status_code == 403


async def test_a_standard_problem_has_no_checker_feedback_page(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """The page exists only for output-checker problems."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        validator_type=ProblemValidatorType.STANDARD,
        results=[(1, "WA")],
        attempts=[],
    )

    assert (await _feedback_page(session, running_contest, team_user, submission_id)).status_code == 404
    assert submission_id not in await _linked_ids(session, running_contest, team_user)


async def test_checker_output_is_escaped_for_the_team(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Markup in either stream is shown as text."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        results=[(1, "WA")],
        attempts=[{"ordinal": 1, "stdout": OUT_SCRIPT, "stderr": ERR_SCRIPT}],
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    _assert_both_streams_escaped(page.text)


async def test_the_team_page_never_offers_checker_source(
    session: AsyncSession, running_contest: Contest, team_user: User
) -> None:
    """Diagnostics and source access are separate: no download, no source link."""
    submission_id = await _checker_submission(
        session, running_contest, team_user, results=[(1, "WA")], attempts=[{"ordinal": 1, "stdout": "fb"}]
    )

    page = await _feedback_page(session, running_contest, team_user, submission_id)

    assert "validator-source" not in page.text
    assert "current active checker" not in page.text.lower()


@pytest.mark.parametrize("role", ["admin", "judge", "uberadmin"])
async def test_staff_read_every_retained_attempt_on_the_review_page(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    admin_user: User,
    judge_user: User,
    uberadmin: UberAdmin,
    role: str,
) -> None:
    """A crash then a contract failure: both attempts, with exit data and typed reasons."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        status=JudgmentStatus.FAILED,
        final_verdict=None,
        results=[(1, "AC"), (2, None)],
        attempts=[
            {"ordinal": 2, "attempt": 1, "reason": OutputCheckerFailureReason.SIGNAL, "exit_signal": signal.SIGSEGV},
            {
                "ordinal": 2,
                "attempt": 2,
                "reason": OutputCheckerFailureReason.CONTRACT_EXIT,
                "stdout": OUT_SCRIPT,
                "stderr": ERR_SCRIPT,
            },
        ],
    )
    actor = {"admin": admin_user, "judge": judge_user, "uberadmin": uberadmin}[role]

    page = await _review_page(session, running_contest, actor, submission_id)

    assert page.status_code == 200, page.text
    assert "Output checker diagnostics" in page.text
    assert "Test case 2 — attempt 1" in page.text and "Test case 2 — attempt 2" in page.text
    assert "Killed by a signal" in page.text and "SIGSEGV" in page.text
    assert "Contract error (exit code 3)" in page.text
    _assert_both_streams_escaped(page.text)


async def test_staff_see_leftover_attempts_labelled_as_another_case(
    session: AsyncSession, running_contest: Contest, team_user: User, admin_user: User
) -> None:
    """Attempts of an earlier case are shown to staff, but never as the stopping case's."""
    submission_id = await _checker_submission(
        session,
        running_contest,
        team_user,
        final_verdict=Verdict.TLE,
        results=[(1, "AC"), (2, "TLE")],
        attempts=[{"ordinal": 1, "verdict": "AC", "stdout": "case one is fine"}],
    )

    page = await _review_page(session, running_contest, admin_user, submission_id)

    assert "case one is fine" in page.text
    assert "Left over from test case 1" in page.text
