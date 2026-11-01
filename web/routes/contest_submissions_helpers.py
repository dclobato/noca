#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple, cast

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.interfaces import ORMOption

from shared.enumerations import RoleEnum, Verdict
from shared.language_registry import highlightjs_language_for_language_id
from shared.services.judge_diagnostics_model import ReaperRequeueSummary
from shared.services.judge_diagnostics_view import load_reaper_requeue_counts
from shared.services.lock_service import get_locks
from web.models import HumanSubmissionConfirmation, Submission, SubmissionJudgment, UberAdmin, User
from web.models.contest import Contest
from web.models.problem import Problem
from web.routes.contest_admin_problem_helpers import _label
from web.services.assorted_utils import format_site_identity
from web.services.chief_judge_permissions import is_chief_judge
from web.services.first_solve_service import first_accepted_submission_ids_by_problem
from web.services.judgment_utils import get_active_judgment
from web.services.submission_service import JudgmentFilter, SubmissionFilters, list_submission_teams
from web.services.team_result_visibility import silence_cutoff

FINAL_PENDING_FILTER = "pending"
"""Value of ``filter_final_verdict`` that keeps submissions whose newest judgment has no final verdict yet."""
_ALLOWED = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE, RoleEnum.TEAM)
DIAGNOSTICS_ROLES = (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE)
"""Roles that see the judge diagnostics of a submission on the review page."""


def _html(response: object) -> HTMLResponse:
    return cast(HTMLResponse, response)


@lru_cache(maxsize=32)
def submission_highlight_assets(language_id: str) -> dict[str, str]:
    """Return cached Highlight.js asset paths for one language."""
    highlight_language = highlightjs_language_for_language_id(language_id)
    return {
        "highlight_language_path": f"highlight/languages/{highlight_language}.min.js",
        "highlight_language_class": f"language-{highlight_language}",
    }


class ConfirmationSlot(NamedTuple):
    """Represents a single judge slot in the verdict confirmation panel."""

    verdict: Verdict | None
    judge_display: str | None
    is_mine: bool = False


class ConfirmationPanelData(NamedTuple):
    """All slot data required to render the 5-slot confirmation panel."""

    autojudge_verdict: Verdict | None
    judge_1: ConfirmationSlot
    judge_2: ConfirmationSlot
    chief_judge: ConfirmationSlot
    final_verdict: Verdict | None


def _build_confirmation_panel(
    judgment: SubmissionJudgment | None,
    actor: UberAdmin | User,
    has_confirmed: bool,
    is_chief_judge: bool = False,
) -> ConfirmationPanelData:
    """Build the 5-slot confirmation panel for the confirm page."""
    empty = ConfirmationSlot(verdict=None, judge_display=None)
    actor_id = getattr(actor, "id", None)

    if judgment is None:
        return ConfirmationPanelData(
            autojudge_verdict=None,
            judge_1=empty,
            judge_2=empty,
            chief_judge=empty,
            final_verdict=None,
        )

    is_admin_view = isinstance(actor, UberAdmin) or (
        isinstance(actor, User) and actor.role in {RoleEnum.ADMIN, RoleEnum.UBERADMIN}
    )
    others_visible = is_admin_view or is_chief_judge or has_confirmed

    confirmations = sorted(judgment.confirmations, key=lambda c: c.created_at)
    chief = next((c for c in confirmations if c.is_chief_confirmation), None)
    non_chief = [c for c in confirmations if not c.is_chief_confirmation]

    def _slot(conf: HumanSubmissionConfirmation | None, visible: bool) -> ConfirmationSlot:
        if conf is None or not visible:
            return empty
        judge_display: str | None = None
        if is_admin_view and conf.judge is not None:
            judge_display = conf.judge.fullname or conf.judge.username
        return ConfirmationSlot(
            verdict=conf.confirmed_verdict,
            judge_display=judge_display,
            is_mine=conf.judge_id == actor_id,
        )

    if chief is not None:
        return ConfirmationPanelData(
            autojudge_verdict=judgment.autojudge_verdict,
            judge_1=empty,
            judge_2=empty,
            chief_judge=_slot(chief, True),
            final_verdict=judgment.final_verdict,
        )

    j1 = non_chief[0] if len(non_chief) > 0 else None
    j2 = non_chief[1] if len(non_chief) > 1 else None
    return ConfirmationPanelData(
        autojudge_verdict=judgment.autojudge_verdict,
        judge_1=_slot(j1, others_visible),
        judge_2=_slot(j2, others_visible),
        chief_judge=empty,
        final_verdict=judgment.final_verdict,
    )


async def load_submission_in_contest(
    session: AsyncSession,
    submission_id: str,
    contest_id: str,
    *options: ORMOption,
) -> Submission | None:
    """Load a submission and ensure it belongs to the target contest."""
    result = await session.execute(select(Submission).where(Submission.id == submission_id).options(*options))
    submission = result.scalar_one_or_none()
    if submission is None or submission.problem.contest_id != contest_id:
        return None
    return submission


class ListingFilters(NamedTuple):
    """Normalized filter state shared by the submissions page and its HTMX partial."""

    filters: SubmissionFilters
    filter_problem_id: str
    filter_autojudge: str
    filter_final_verdict: str
    filter_judgment: str
    filter_team_id: str
    filter_team_options: list[tuple[str, str]]


async def build_listing_filters(
    session: AsyncSession,
    contest: Contest,
    actor: UberAdmin | User,
    problem_map: dict[str, str],
    *,
    filter_problem_id: str = "",
    filter_autojudge: str = "",
    filter_final_verdict: str = "",
    filter_judgment: str = "",
    filter_team_id: str = "",
) -> ListingFilters:
    """Normalize the raw listing filters and resolve the team filter options.

    Args:
        session: Open database session.
        contest: Contest whose submissions are listed.
        actor: The viewer.
        problem_map: Known problem ids keyed to their display labels.
        filter_problem_id: Raw ``filter_problem_id`` query value.
        filter_autojudge: Raw ``filter_autojudge`` query value.
        filter_final_verdict: Raw ``filter_final_verdict`` query value.
        filter_judgment: Raw ``filter_judgment`` query value.
        filter_team_id: Raw ``filter_team_id`` query value.

    Returns:
        The normalized filters and the display values for the filter form.
    """
    can_filter_by_team = _can_filter_submissions_by_team(actor, contest)
    filter_teams = await list_submission_teams(session, contest) if can_filter_by_team else []
    filter_team_options = _build_team_filter_options(filter_teams)
    normalized_filter_problem_id = filter_problem_id if filter_problem_id in problem_map else ""
    valid_team_ids = {team.id for team in filter_teams}
    normalized_filter_team_id = filter_team_id if filter_team_id in valid_team_ids else ""
    autojudge_verdict = _normalize_verdict_filter(filter_autojudge)
    final_verdict = _normalize_verdict_filter(filter_final_verdict)
    final_pending = filter_final_verdict == FINAL_PENDING_FILTER
    judgment_state = _normalize_judgment_filter(filter_judgment)
    return ListingFilters(
        filters=SubmissionFilters(
            problem_id=normalized_filter_problem_id or None,
            team_id=normalized_filter_team_id or None,
            autojudge_verdict=autojudge_verdict,
            final_verdict=final_verdict,
            final_pending=final_pending,
            judgment_state=judgment_state,
        ),
        filter_problem_id=normalized_filter_problem_id,
        filter_autojudge=autojudge_verdict.value if autojudge_verdict else "",
        filter_final_verdict=FINAL_PENDING_FILTER if final_pending else (final_verdict.value if final_verdict else ""),
        filter_judgment=judgment_state or "",
        filter_team_id=normalized_filter_team_id,
        filter_team_options=filter_team_options,
    )


async def _build_reaper_requeue_map(
    session: AsyncSession, actor: UberAdmin | User, submissions: list[Submission]
) -> dict[str, ReaperRequeueSummary]:
    """Return the reaper requeue count of each listed submission's newest judgment (#348).

    Only the roles that see the judge diagnostics on the review page
    (``DIAGNOSTICS_ROLES``) get counts; any other actor gets ``{}`` and the
    query never runs, so the template gate is not the only guard.

    The judgment is the one the list row already shows: the last of the
    submission's judgments sorted by ``created_at``, the same stable rule (and
    tie-break) as ``s.judgments | sort(attribute='created_at') | last`` in
    ``contest/submissions_list.html``. It agrees with ``diagnostics_judgment``
    of the review page, because a superseded judgment always has a newer
    successor.

    Args:
        session: Open database session.
        actor: The viewer.
        submissions: The listed submissions, with their judgments loaded.

    Returns:
        Summaries keyed by judgment id.
    """
    if actor.role not in DIAGNOSTICS_ROLES:
        return {}
    newest: dict[str, str | None] = {}
    for submission in submissions:
        if submission.judgments:
            judgment = sorted(submission.judgments, key=lambda item: item.created_at)[-1]
            newest[judgment.id] = judgment.status
    return await load_reaper_requeue_counts(session, domain="contest", judgments=newest)


def _access_blocked(actor: UberAdmin | User, contest: Contest) -> bool:
    return actor.role not in (RoleEnum.UBERADMIN, RoleEnum.ADMIN) and not (contest.is_running or contest.is_past)


def _team_submissions_are_blind(actor: UberAdmin | User, contest: Contest) -> bool:
    return isinstance(actor, User) and actor.role == RoleEnum.TEAM and silence_cutoff(contest) is not None


def _can_filter_submissions_by_team(actor: UberAdmin | User, contest: Contest) -> bool:
    """Return whether the actor may see and use the Submissions team filter."""
    if actor.role in (RoleEnum.UBERADMIN, RoleEnum.ADMIN):
        return True
    return is_chief_judge(actor, contest)


def _normalize_verdict_filter(value: str) -> Verdict | None:
    """Return a valid verdict filter, or no filter for unknown values."""
    try:
        return Verdict(value)
    except ValueError:
        return None


def _normalize_judgment_filter(value: str) -> JudgmentFilter | None:
    """Return a valid ``filter_judgment`` value, or no filter for unknown ones."""
    if value == "not_done":
        return "not_done"
    if value == "pending_human":
        return "pending_human"
    return None


def _build_team_filter_options(teams: list[User]) -> list[tuple[str, str]]:
    """Return Submissions team filter options ordered by their display labels."""
    options = [
        (
            team.id,
            format_site_identity(
                team.site.sitename if team.site is not None else None,
                team.fullname or team.username,
            ),
        )
        for team in teams
    ]
    return sorted(options, key=lambda option: (option[1].casefold(), option[0]))


async def _build_problem_map(session: AsyncSession, contest: Contest) -> dict[str, str]:
    result = await session.execute(select(Problem).where(Problem.contest_id == contest.id).order_by(Problem.ordinal))
    return {p.id: _label(p.ordinal) for p in result.scalars().all()}


async def _build_first_balloon_submission_ids(session: AsyncSession, contest: Contest) -> set[str]:
    first_by_problem = await first_accepted_submission_ids_by_problem(session, contest)
    return set(first_by_problem.values())


async def _build_review_lock_context(
    request: Request, contest: Contest, submissions: list[Submission]
) -> tuple[bool, dict[str, str]]:
    judgment_ids: list[str] = []
    for submission in submissions:
        active_judgment = get_active_judgment(submission)
        if active_judgment is not None:
            judgment_ids.append(active_judgment.id)

    lock_batch = await get_locks(
        request.app.state.valkey_runtime,
        kind="review",
        contest_id=contest.id,
        resource_ids=judgment_ids,
    )
    return lock_batch.service_available, {
        judgment_id: lock.holder_id for judgment_id, lock in lock_batch.locks_by_resource_id.items()
    }
