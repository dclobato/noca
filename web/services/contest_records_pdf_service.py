#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Complete, administrative snapshots of contest clarifications and submissions."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload

from shared.enumerations import RoleEnum
from shared.services.clarification_ownership import clarification_in_contest
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from web.models.clarification import Clarification
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem
from web.models.submission import Submission, SubmissionJudgment
from web.models.users import User
from web.routes.contest_admin_problem_helpers import _label
from web.services.judgment_utils import get_active_judgment
from web.version import APP_VERSION

RecordsKind = Literal["clarifications", "submissions"]


def _time(seconds: int | None) -> str:
    """Format a contest-relative timestamp with second precision."""
    if seconds is None:
        return "—"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


async def _actors(session: AsyncSession, contest: Contest) -> dict[str, str]:
    """Read only public identity fields for actors belonging to this contest."""
    rows = await session.execute(select(User.id, User.fullname, User.username).where(User.contest_id == contest.id))
    return {row.id: f"{row.fullname} ({row.username})" for row in rows}


async def _clarifications(session: AsyncSession, contest: Contest, actors: dict[str, str]) -> list[dict[str, Any]]:
    """Include hidden, private, unanswered, and announcement records in time order."""
    result = await session.execute(
        select(Clarification)
        .where(clarification_in_contest(contest.id))
        .options(joinedload(Clarification.problem).load_only(Problem.ordinal, Problem.title))
        .order_by(Clarification.created_timestamp_seconds, Clarification.created_at, Clarification.id)
    )
    return [
        {
            "id": item.id,
            "announcement": item.is_announcement,
            "time": _time(item.created_timestamp_seconds),
            "minutes": item.created_timestamp_seconds // 60 if item.created_timestamp_seconds is not None else None,
            "author": actors.get(item.team_id, item.team_id) if item.team_id else "System",
            "problem": f"{_label(item.problem.ordinal)} — {item.problem.title}" if item.problem else "General",
            "question": item.question,
            "answer": item.answer,
            "answered_by": actors.get(item.judge_id, item.judge_id) if item.judge_id else "Not recorded",
            "answered_time": _time(item.answered_timestamp_seconds),
            "answered_minutes": item.answered_timestamp_seconds // 60
            if item.answered_timestamp_seconds is not None
            else None,
            "hidden": item.hidden,
            "public": item.is_contest_public,
        }
        for item in result.scalars()
    ]


async def _submissions(session: AsyncSession, contest: Contest, actors: dict[str, str]) -> list[dict[str, Any]]:
    """Load submission metadata and judging decisions without loading source code."""
    judgments = selectinload(Submission.judgments).load_only(
        SubmissionJudgment.created_at,
        SubmissionJudgment.status,
        SubmissionJudgment.autojudge_verdict,
        SubmissionJudgment.test_data_generation,
        SubmissionJudgment.final_verdict,
    )
    result = await session.execute(
        select(Submission)
        .join(Problem, Submission.problem_id == Problem.id)
        .join(User, Submission.team_id == User.id)
        .where(Problem.contest_id == contest.id, User.contest_id == contest.id, User.role == RoleEnum.TEAM)
        .options(
            load_only(Submission.id, Submission.timestamp_seconds),
            joinedload(Submission.problem).load_only(Problem.ordinal, Problem.title, Problem.artifact_generation),
            joinedload(Submission.team).load_only(User.fullname, User.username),
            joinedload(Submission.language).load_only(Language.name, Language.version),
            judgments.selectinload(SubmissionJudgment.confirmations),
            judgments.selectinload(SubmissionJudgment.overrides),
        )
        .execution_options(populate_existing=True)
        .order_by(Submission.timestamp_seconds, Submission.created_at, Submission.id)
    )
    return [_submission_row(item, contest, actors) for item in result.scalars()]


def _submission_row(submission: Submission, contest: Contest, actors: dict[str, str]) -> dict[str, Any]:
    """Keep all decisions on the active judgment, including its latest chief override."""
    judgment = get_active_judgment(submission)
    human_default = "N/A" if contest.autojudge_only else "Pending"
    judges: list[str] = []
    human_decisions: list[dict[str, str]] = []
    chief = "N/A"
    chief_decision: dict[str, str] | None = None
    if judgment:
        confirmations = sorted(judgment.confirmations, key=lambda item: (item.created_at, item.id))
        for item in confirmations:
            author = actors.get(item.judge_id, item.judge_id)
            if item.is_chief_confirmation:
                chief = item.confirmed_verdict.value
                chief_decision = {"stage": "Chief judge", "verdict": chief, "author": author}
            else:
                judges.append(item.confirmed_verdict.value)
                human_decisions.append({"stage": f"Judge {len(judges)}", "verdict": judges[-1], "author": author})
        if judgment.overrides:
            override = max(judgment.overrides, key=lambda item: (item.created_at, item.id))
            chief = override.new_verdict.value
            chief_decision = {
                "stage": "Chief judge (override)",
                "verdict": chief,
                "author": actors.get(override.overridden_by, override.overridden_by),
            }
        if chief_decision is not None:
            human_decisions.append(chief_decision)
    language = f"{submission.language.name} - {submission.language.version or 'N/A'}"
    return {
        "id": submission.id,
        "time": _time(submission.timestamp_seconds),
        "minutes": submission.timestamp_seconds // 60,
        "problem": _label(submission.problem.ordinal),
        "language": language,
        "team": f"{submission.team.fullname} ({submission.team.username})",
        "status": judgment.status.value if judgment else "No active judgment",
        "autojudge": judgment.autojudge_verdict.value if judgment and judgment.autojudge_verdict else "Pending",
        "judge1": judges[0] if judges else human_default,
        "judge2": "\n".join(judges[1:]) if len(judges) > 1 else human_default,
        "chief": chief,
        "human_decisions": human_decisions,
        "final": judgment.final_verdict.value if judgment and judgment.final_verdict else "Pending",
    }


async def build_contest_records_spec(
    session: AsyncSession, contest: Contest, kind: RecordsKind, *, brand_name: str, base_url: str = ""
) -> RenderJobSpec:
    """Snapshot every record for an admin PDF independent of operational page filters.

    Args:
        session: Authorized contest database session.
        contest: Contest being exported.
        kind: Clarifications or team submissions.
        brand_name: Public brand used in the PDF footer.
        base_url: Web URL base for absolute submission review links.

    Returns:
        A content-addressed print job with plain, escaped record text.
    """
    actors = await _actors(session, contest)
    rows = await (
        _clarifications(session, contest, actors)
        if kind == "clarifications"
        else _submissions(session, contest, actors)
    )
    problems: list[dict[str, str]] = []
    if kind == "submissions":
        rows = [
            {**row, "url": f"{base_url.rstrip('/')}/c/{contest.login_slug}/submissions/{row['id']}/review"}
            for row in rows
        ]
        problems = [
            {"letter": _label(row.ordinal), "title": row.title}
            for row in await session.execute(
                select(Problem.ordinal, Problem.title)
                .where(Problem.contest_id == contest.id)
                .order_by(Problem.ordinal, Problem.id)
            )
        ]
    title = "Clarifications" if kind == "clarifications" else "Submissions"
    return RenderJobSpec(
        RenderTemplate.CONTEST_RECORDS,
        fields={"title": f"{contest.contest_name} — {title}", "layout_version": "5"},
        data={
            "kind": kind,
            "contest_name": contest.contest_name,
            "rows": rows,
            **({"problems": problems} if kind == "submissions" else {}),
        },
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )
