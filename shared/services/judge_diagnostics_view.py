#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read model of the judge diagnostics history for the admin submission pages.

Turns the ``judge_dispatches`` and ``judge_case_attempts`` rows of one Contest
or Arena judgment, in either judge mode, into the measures the pages show. Every measure is
derived from recorded timestamps only: a missing value stays ``None`` and the
templates print "Not available", never zero or an estimate (#339, #340).

The history records a case only when one of its attempts finishes, so it can say
how many cases completed but never how many started; see
:func:`shared.services.judge_diagnostics_model.dispatch_progress`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import (
    arena_problems,
    arena_submission_interactive_attempts,
    arena_submission_judgments,
    arena_submissions,
    arena_test_cases,
    judge_case_attempts,
    judge_dispatches,
    problems,
    submission_interactive_attempts,
    submission_judgments,
    submissions,
    test_cases,
)
from shared.enumerations import DispatchState, JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.judge_diagnostics_model import (
    DispatchView,
    JudgmentDiagnostics,
    ReaperRequeueSummary,
    as_utc,
    dispatch_progress,
    reaper_requeue_summary,
    retained_transcript_notice,
    seconds_between,
)
from shared.services.pagination_service import Pagination, clamp_page

DiagnosticsDomain = Literal["contest", "arena"]

CASES_PER_PAGE = 50
_TERMINAL_STATUSES = frozenset({JudgmentStatus.DONE.value, JudgmentStatus.FAILED.value})


@dataclass(frozen=True)
class _Domain:
    """Tables that hold one domain's judgments and their history owner column."""

    judgments: Table
    submissions: Table
    problems: Table
    test_cases: Table
    retained_attempts: Table
    owner_column: str


_DOMAINS: dict[str, _Domain] = {
    "contest": _Domain(
        submission_judgments,
        submissions,
        problems,
        test_cases,
        submission_interactive_attempts,
        "submission_judgment_id",
    ),
    "arena": _Domain(
        arena_submission_judgments,
        arena_submissions,
        arena_problems,
        arena_test_cases,
        arena_submission_interactive_attempts,
        "arena_judgment_id",
    ),
}


async def build_judgment_diagnostics(
    session: AsyncSession,
    *,
    domain: DiagnosticsDomain,
    judgment_id: str,
    now: datetime | None = None,
) -> JudgmentDiagnostics | None:
    """Load the diagnostics summary of one judgment.

    Args:
        session: Open database session.
        domain: ``"contest"`` or ``"arena"``.
        judgment_id: The judgment shown on the submission page.
        now: Reference time for provisional elapsed values; defaults to now.

    Returns:
        The summary, or ``None`` when the judgment does not exist.
    """
    tables = _DOMAINS[domain]
    judgments = tables.judgments
    now = now or datetime.now(UTC)
    judgment = (
        await session.execute(
            select(
                judgments.c.id,
                judgments.c.status,
                judgments.c.created_at,
                judgments.c.started_at,
                judgments.c.finished_at,
                judgments.c.max_wall_time_ms,
                judgments.c.attempt_token,
                tables.submissions.c.problem_id,
                tables.problems.c.validator_type,
            )
            .join(tables.submissions, tables.submissions.c.id == judgments.c.submission_id)
            .join(tables.problems, tables.problems.c.id == tables.submissions.c.problem_id)
            .where(judgments.c.id == judgment_id)
        )
    ).one_or_none()
    if judgment is None:
        return None
    total_cases = int(
        await session.scalar(
            select(func.count())
            .select_from(tables.test_cases)
            .where(tables.test_cases.c.problem_id == judgment.problem_id)
        )
        or 0
    )
    status = str(getattr(judgment.status, "value", judgment.status))
    provisional = status not in _TERMINAL_STATUSES
    created_at = as_utc(judgment.created_at)
    started_at = as_utc(judgment.started_at)
    finished_at = as_utc(judgment.finished_at)
    dispatches = await _load_dispatches(
        session,
        tables,
        judgment_id,
        current_token=judgment.attempt_token,
        running=provisional,
        total_cases=total_cases,
        now=now,
    )
    interactive = judgment.validator_type == ProblemValidatorType.INTERACTIVE
    retained = (
        (
            await session.execute(
                select(
                    tables.retained_attempts.c.test_case_ordinal,
                    tables.retained_attempts.c.attempt_number,
                    tables.retained_attempts.c.transcript,
                )
                .where(tables.retained_attempts.c.judgment_id == judgment_id)
                .order_by(tables.retained_attempts.c.attempt_number)
            )
        )
        .mappings()
        .all()
    )
    return JudgmentDiagnostics(
        judgment_id=judgment_id,
        interactive=interactive,
        status=status,
        provisional=provisional,
        legacy=not dispatches,
        created_at=created_at or now,
        started_at=started_at,
        finished_at=finished_at,
        total_seconds=None if provisional else seconds_between(created_at, finished_at),
        total_elapsed_seconds=seconds_between(created_at, now) if provisional else None,
        last_execution_seconds=None if provisional else seconds_between(started_at, finished_at),
        max_wall_time_ms=judgment.max_wall_time_ms,
        total_cases=total_cases,
        dispatches=dispatches,
        transcript=retained_transcript_notice(retained) if interactive else None,
    )


async def _load_dispatches(
    session: AsyncSession,
    tables: _Domain,
    judgment_id: str,
    *,
    current_token: str | None,
    running: bool,
    total_cases: int,
    now: datetime,
) -> tuple[DispatchView, ...]:
    """Return the judgment's dispatches, newest first, with their progress.

    Only the dispatch holding the judgment's current claim (``current_token``)
    can be running, and only while the judgment itself is not terminal (``running``).
    A row still marked active under an older token lost the claim without
    recording it, so it gets no elapsed time and reads as abandoned.
    """
    owner = judge_dispatches.c[tables.owner_column]
    rows = (
        await session.execute(
            select(judge_dispatches)
            .where(owner == judgment_id)
            .order_by(judge_dispatches.c.dispatched_at, judge_dispatches.c.id)
        )
    ).all()
    if not rows:
        return ()
    case_rows: dict[str, list[tuple[int, int, Verdict | str | None, str | None]]] = {row.id: [] for row in rows}
    for case in await session.execute(
        select(
            judge_case_attempts.c.dispatch_id,
            judge_case_attempts.c.test_case_ordinal,
            judge_case_attempts.c.attempt_number,
            judge_case_attempts.c.verdict,
            judge_case_attempts.c.failure_reason,
        ).where(judge_case_attempts.c.dispatch_id.in_(list(case_rows)))
    ):
        case_rows[case.dispatch_id].append(
            (case.test_case_ordinal, case.attempt_number, case.verdict, case.failure_reason)
        )
    views: list[DispatchView] = []
    for number, row in enumerate(rows, start=1):
        dispatched_at = as_utc(row.dispatched_at) or now
        finished_at = as_utc(row.finished_at)
        is_current = current_token is not None and row.attempt_token == current_token
        active = row.state == DispatchState.ACTIVE.value
        running_now = active and is_current and running and finished_at is None
        progress_state = DispatchState.ABANDONED.value if active and not is_current else row.state
        views.append(
            DispatchView(
                id=row.id,
                number=number,
                judge_mode=row.judge_mode,
                state=row.state,
                end_reason=row.end_reason,
                worker_id=row.worker_id,
                requeue_count=row.requeue_count,
                queued_at=as_utc(row.queued_at) or dispatched_at,
                queued_at_source=row.queued_at_source,
                dispatched_at=dispatched_at,
                finished_at=finished_at,
                queue_seconds=(dispatched_at - (as_utc(row.queued_at) or dispatched_at)).total_seconds(),
                duration_seconds=seconds_between(dispatched_at, finished_at),
                elapsed_seconds=seconds_between(dispatched_at, now) if running_now else None,
                progress=dispatch_progress(case_rows[row.id], state=progress_state, total_cases=total_cases),
                is_current=is_current,
            )
        )
    return tuple(reversed(views))


async def load_reaper_requeue_counts(
    session: AsyncSession,
    *,
    domain: DiagnosticsDomain,
    judgments: Mapping[str, str | None],
) -> dict[str, ReaperRequeueSummary]:
    """Return the reaper requeue count of each judgment on one list page (#348).

    One aggregate query per page, ``MAX(requeue_count) ... GROUP BY`` the owner
    column, served by the owner's partial index. It reads no case rows and no
    transcripts. See :func:`shared.services.judge_diagnostics_model.reaper_requeue_summary`
    for the rule and ``docs/JUDGE_DIAGNOSTICS.md`` for what the count means.

    Args:
        session: Open database session.
        domain: ``"contest"`` or ``"arena"``.
        judgments: The page's judgment ids mapped to their ``JudgmentStatus`` value.

    Returns:
        One summary per judgment id in ``judgments``.
    """
    if not judgments:
        return {}
    owner = judge_dispatches.c[_DOMAINS[domain].owner_column]
    rows = await session.execute(
        select(owner, func.max(judge_dispatches.c.requeue_count)).where(owner.in_(list(judgments))).group_by(owner)
    )
    maxima: dict[str, int] = {str(row[0]): int(row[1]) for row in rows}
    return {
        judgment_id: reaper_requeue_summary(maxima.get(judgment_id), _status_value(status))
        for judgment_id, status in judgments.items()
    }


def _status_value(status: object) -> str | None:
    """Return a judgment status as its plain string value, or ``None``."""
    if status is None:
        return None
    return str(getattr(status, "value", status))


async def dispatch_belongs_to_judgment(
    session: AsyncSession, *, domain: DiagnosticsDomain, dispatch_id: str, judgment_id: str
) -> bool:
    """Report whether a dispatch belongs to the given judgment.

    Args:
        session: Open database session.
        domain: ``"contest"`` or ``"arena"``.
        dispatch_id: Dispatch named in the request.
        judgment_id: The judgment the page is allowed to show.

    Returns:
        True only for a dispatch owned by that judgment.
    """
    owner = judge_dispatches.c[_DOMAINS[domain].owner_column]
    found = await session.scalar(
        select(judge_dispatches.c.id).where(judge_dispatches.c.id == dispatch_id, owner == judgment_id)
    )
    return found is not None


async def load_dispatch_cases(
    session: AsyncSession, *, dispatch_id: str, page: int, per_page: int = CASES_PER_PAGE
) -> Pagination[Mapping[str, Any]]:
    """Return one page of a dispatch's case rows, ordered by case and attempt.

    Never reads transcripts: case rows hold no protocol text. Each row carries
    its dispatch's ``judge_mode``, so the page can mark interactive-only
    columns "Not applicable" on standard rows.

    Args:
        session: Open database session.
        dispatch_id: A dispatch already checked with :func:`dispatch_belongs_to_judgment`.
        page: Requested one-based page; clamped to the available range.
        per_page: Rows per page.

    Returns:
        The page of case rows with pagination metadata.
    """
    cases = judge_case_attempts
    total = int(
        await session.scalar(select(func.count()).select_from(cases).where(cases.c.dispatch_id == dispatch_id)) or 0
    )
    page = clamp_page(page, total=total, per_page=per_page)
    rows = (
        (
            await session.execute(
                select(cases, judge_dispatches.c.judge_mode)
                .join(judge_dispatches, judge_dispatches.c.id == cases.c.dispatch_id)
                .where(cases.c.dispatch_id == dispatch_id)
                .order_by(cases.c.test_case_ordinal, cases.c.attempt_number)
                .limit(per_page)
                .offset((page - 1) * per_page)
            )
        )
        .mappings()
        .all()
    )
    items = [{**row, "started_at": as_utc(row["started_at"])} for row in rows]
    return Pagination(items=items, page=page, per_page=per_page, total=total)
