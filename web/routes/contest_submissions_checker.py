#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker diagnostics on Contest submissions (#15).

A team has no submission page, so its checker feedback gets one of its own,
reached from its Submissions row. The team sees exactly one of three states,
and none while silence withholds the submission's result:

* **feedback** -- the checker's "Validation result" and "Validation errors"
  for the case judging stopped on, when the checker exited cleanly and its
  verdict is the final verdict the team sees (judges who confirmed or set
  another verdict would otherwise be contradicted);
* **failure** -- a generic internal judging failure, for a ``FAILED`` judgment
  (a checker contract failure) or one held for operator repair (a crash,
  timeout, resource or staging failure), without any detail;
* **none** -- anything else: judging still running, or nothing to show.

Staff see every retained attempt, with full details, on the review page.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import selectinload

from shared.db_schema import submission_output_checker_attempts
from shared.enumerations import JudgmentStatus, ProblemValidatorType, RoleEnum
from shared.services.checker_attempt_view import (
    INTERNAL_JUDGING_FAILURE_MESSAGE,
    CheckerAttemptView,
    clean_feedback,
    load_checker_attempts,
    stopping_case_ordinal,
)
from web.dependencies import ContestContext, ensure_allowed_role, get_contest_context
from web.models import Submission, SubmissionJudgment, SubmissionTestResult
from web.models.contest import Contest
from web.routes.contest_admin_problem_helpers import _label
from web.routes.contest_submissions_diagnostics import diagnostics_judgment
from web.routes.contest_submissions_helpers import DIAGNOSTICS_ROLES, _html, load_submission_in_contest
from web.services.judgment_utils import is_held_judgment
from web.services.team_result_visibility import (
    TeamSubmissionResult,
    current_team_judgment,
    team_result_masked,
    team_submission_views,
)

router = APIRouter(prefix="/c/{slug}/submissions", tags=["contest_submissions"])

FeedbackState = Literal["feedback", "failure", "none"]


def _stopping_ordinal(judgment: SubmissionJudgment) -> int | None:
    """Return the case ``judgment`` stopped on, from its per-case results."""
    return stopping_case_ordinal(
        (result.test_case_ordinal, result.verdict.value if result.verdict is not None else None)
        for result in judgment.test_results
    )


def _is_checker(submission: Submission) -> bool:
    """Return whether the submission's problem is judged by an output checker."""
    return submission.problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER


def team_checker_feedback_ids(
    contest: Contest, submissions: Sequence[Submission], team_results: dict[str, TeamSubmissionResult]
) -> set[str]:
    """Return the team's submissions whose rows link to their checker feedback.

    A row links when its page has something to say: a visible final verdict, or
    an internal judging failure. Silence-masked submissions never link.

    Args:
        contest: The contest.
        submissions: The team's listed submissions, with problem and judgments loaded.
        team_results: The team's visible results, keyed by submission id.

    Returns:
        set[str]: The ids of the rows that link.
    """
    linked: set[str] = set()
    for submission in submissions:
        if not _is_checker(submission) or team_result_masked(contest, submission):
            continue
        visible = team_results.get(str(submission.id))
        newest = current_team_judgment(submission)
        decided = visible is not None and (visible.final_verdict is not None or visible.status == JudgmentStatus.FAILED)
        if decided or (newest is not None and is_held_judgment(newest)):
            linked.add(str(submission.id))
    return linked


async def _team_state(ctx: ContestContext, submission: Submission) -> tuple[FeedbackState, CheckerAttemptView | None]:
    """Decide what the submitting team may see of its checker's run.

    Args:
        ctx: Contest context of the submitting team.
        submission: Its submission, with judgments and their results loaded.

    Returns:
        The state, and the clean attempt to show for ``"feedback"``.
    """
    if team_result_masked(ctx.contest, submission):
        return "none", None
    views, _ = await team_submission_views(ctx.session, ctx.contest, [submission])
    visible = views[str(submission.id)]
    newest = current_team_judgment(submission)
    if newest is None:
        return "none", None
    if visible.status == JudgmentStatus.FAILED or is_held_judgment(newest):
        return "failure", None
    if visible.final_verdict is None:
        return "none", None
    attempts = await load_checker_attempts(ctx.session, submission_output_checker_attempts, "judgment_id", newest.id)
    feedback = clean_feedback(attempts, _stopping_ordinal(newest))
    if feedback is None or feedback.checker_verdict != visible.final_verdict.value:
        return "none", None
    return "feedback", feedback


async def build_review_checker_context(ctx: ContestContext, submission: Submission) -> dict[str, Any]:
    """Build the review page's output-checker section for staff.

    It shows every retained attempt of the current judgment -- a ``FAILED`` one
    included, as in the judge diagnostics -- also on an accepted judgment.

    Args:
        ctx: Contest context of an actor allowed on the review page.
        submission: Submission with problem, judgments and their results loaded.

    Returns:
        The context keys, or an empty mapping outside checker problems.
    """
    if not _is_checker(submission) or ctx.actor.role not in DIAGNOSTICS_ROLES:
        return {}
    judgment = diagnostics_judgment(submission)
    if judgment is None:
        return {"checker_attempts": [], "checker_stopping_ordinal": None}
    attempts = await load_checker_attempts(ctx.session, submission_output_checker_attempts, "judgment_id", judgment.id)
    return {"checker_attempts": attempts, "checker_stopping_ordinal": _stopping_ordinal(judgment)}


@router.get(
    "/{submission_id}/checker-feedback",
    response_class=HTMLResponse,
    name="submission_checker_feedback",
)
async def checker_feedback(
    request: Request,
    submission_id: str,
    ctx: ContestContext = Depends(get_contest_context),
) -> HTMLResponse:
    """Render a team's output-checker feedback for one of its submissions.

    Args:
        request: Current request.
        submission_id: The team's submission.
        ctx: Contest context with the authenticated actor.

    Returns:
        The feedback page.

    Raises:
        HTTPException: 403 for any role but a team; 404 for a submission of
            another team or contest, or one not judged by an output checker.
    """
    ensure_allowed_role(ctx.actor, (RoleEnum.TEAM,))
    submission = await load_submission_in_contest(
        ctx.session,
        submission_id,
        ctx.contest.id,
        selectinload(Submission.problem),
        selectinload(Submission.language),
        selectinload(Submission.judgments)
        .selectinload(SubmissionJudgment.test_results)
        .selectinload(SubmissionTestResult.test_case),
    )
    if submission is None or submission.team_id != ctx.actor.id or not _is_checker(submission):
        raise HTTPException(status_code=404)
    state, feedback = await _team_state(ctx, submission)
    return _html(
        request.app.state.templates.TemplateResponse(
            request,
            "submissions/checker_feedback.html",
            {
                "current_user": ctx.actor,
                "contest": ctx.contest,
                "submission": submission,
                "problem_label": _label(submission.problem.ordinal),
                "feedback_state": state,
                "feedback": feedback,
                "internal_failure_message": INTERNAL_JUDGING_FAILURE_MESSAGE,
            },
        )
    )
