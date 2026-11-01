#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Submission-time visibility for the team's Submissions page and dashboard."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, Verdict
from web.models.contest import Contest
from web.models.submission import Submission
from web.services.first_solve_service import first_accepted_submission_ids_by_problem


@dataclass(frozen=True, slots=True)
class TeamSubmissionResult:
    """The only judgment fields sent to a team, including HTML data attributes."""

    status: JudgmentStatus
    final_verdict: Verdict | None
    autojudge_verdict: None = None


def silence_cutoff(contest: Contest) -> datetime | None:
    """Return the silence boundary until an ended contest's results are released."""
    if contest.is_past and contest.release_scoreboard_after_end:
        return None
    if not contest.are_submissions_blind:
        return None
    return contest.start_time + timedelta(minutes=contest.stop_answers_after)


def team_result_eligibility(contest: Contest) -> ColumnElement[bool]:
    """SQL predicate for results a team may see under submission-time silence."""
    from sqlalchemy import true

    if silence_cutoff(contest) is None:
        return true()
    return Submission.timestamp_seconds <= contest.stop_answers_after * 60


async def team_submission_views(
    session: AsyncSession, contest: Contest, submissions: list[Submission]
) -> tuple[dict[str, TeamSubmissionResult], set[str]]:
    """Keep eligible verdicts live and mask every field on post-silence submissions."""
    cutoff_seconds = contest.stop_answers_after * 60 if silence_cutoff(contest) is not None else None
    first = await first_accepted_submission_ids_by_problem(session, contest, submitted_before_seconds=cutoff_seconds)
    results: dict[str, TeamSubmissionResult] = {}
    for submission in submissions:
        if cutoff_seconds is not None and submission.timestamp_seconds > cutoff_seconds:
            results[str(submission.id)] = TeamSubmissionResult(JudgmentStatus.JUDGING, None)
            continue
        newest = max(submission.judgments, key=lambda row: (row.created_at, row.id), default=None)
        verdict = newest.final_verdict if newest is not None else None
        status = newest.status if newest is not None else JudgmentStatus.QUEUED
        if status == JudgmentStatus.DONE and verdict is None:
            status = JudgmentStatus.JUDGING
        results[str(submission.id)] = TeamSubmissionResult(status, verdict)
    return results, set(first.values())
