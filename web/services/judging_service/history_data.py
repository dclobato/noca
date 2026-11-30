#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Set-based history loading shared by review pages and administrative reports."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only
from sqlalchemy.orm.attributes import set_committed_value

from shared.contest_events import ContestEventKind
from web.models import (
    Contest,
    ContestEvent,
    HumanSubmissionConfirmation,
    Problem,
    ProblemLimitChangeBatch,
    ProblemLimitChangeBatchSubmission,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    UberAdmin,
    User,
    VerdictOverride,
)
from web.models.judgment_recovery import JudgmentRecoveryBatch


@dataclass
class HistoryData:
    """Loaded history graph with contest-scoped identities and provenance."""

    submissions: list[Submission]
    users: dict[str, User]
    uberadmins: dict[str, UberAdmin]
    limit_batches: dict[str, ProblemLimitChangeBatch]
    recovery_batches: dict[str, JudgmentRecoveryBatch]
    batch_by_judgment: dict[str, str]
    fix_events: dict[str, ContestEvent]

    def user_name(self, actor_id: str | None) -> str | None:
        """Return a contest user's current display name, when available."""
        actor = self.users.get(actor_id or "")
        return (actor.fullname or actor.username) if actor else None

    def uberadmin_name(self, actor_id: str | None) -> str | None:
        """Return the available global identity independently of contest users."""
        actor = self.uberadmins.get(actor_id or "")
        return actor.username if actor else None


async def load_history_data(
    session: AsyncSession,
    contest: Contest,
    submission_id: str | None = None,
) -> HistoryData:
    """Load the entire graph with a fixed number of set queries, without source code.

    Subqueries, rather than expanding lists or ORM select-in batches, keep the
    statement count constant even for contests with thousands of judgments.
    Relationships populated here contain exactly the authorized scope.
    """
    scope = (
        select(Submission.id)
        .join(Problem)
        .join(User, Submission.team_id == User.id)
        .where(Problem.contest_id == contest.id, User.contest_id == contest.id)
    )
    if submission_id is not None:
        scope = scope.where(Submission.id == submission_id)
    rows = list(
        await session.scalars(
            select(Submission)
            .where(Submission.id.in_(scope))
            .options(
                load_only(
                    Submission.id,
                    Submission.created_at,
                    Submission.timestamp_seconds,
                    Submission.problem_id,
                    Submission.team_id,
                    Submission.language_id,
                ),
                joinedload(Submission.problem),
                joinedload(Submission.team).load_only(User.id, User.fullname, User.username),
                joinedload(Submission.language),
            )
            .order_by(Submission.timestamp_seconds, Submission.created_at, Submission.id)
        )
    )
    judgment_scope = select(SubmissionJudgment.id).where(SubmissionJudgment.submission_id.in_(scope))
    judgments = list(
        await session.scalars(
            select(SubmissionJudgment)
            .where(SubmissionJudgment.id.in_(judgment_scope))
            .order_by(SubmissionJudgment.created_at, SubmissionJudgment.id)
        )
    )
    audits = await session.scalars(
        select(SubmissionJudgmentAudit)
        .where(
            SubmissionJudgmentAudit.judgment_id.in_(judgment_scope),
            SubmissionJudgmentAudit.submission_id.in_(scope),
        )
        .order_by(SubmissionJudgmentAudit.created_at, SubmissionJudgmentAudit.id)
    )
    audit_by_judgment: dict[str, list[SubmissionJudgmentAudit]] = defaultdict(list)
    for audit in audits:
        audit_by_judgment[audit.judgment_id].append(audit)
    confirmations = await session.scalars(
        select(HumanSubmissionConfirmation)
        .where(
            HumanSubmissionConfirmation.judgment_id.in_(judgment_scope),
        )
        .order_by(HumanSubmissionConfirmation.created_at, HumanSubmissionConfirmation.id)
    )
    confirmation_by_judgment: dict[str, list[HumanSubmissionConfirmation]] = defaultdict(list)
    for confirmation in confirmations:
        confirmation_by_judgment[confirmation.judgment_id].append(confirmation)
    overrides = await session.scalars(
        select(VerdictOverride)
        .where(
            VerdictOverride.judgment_id.in_(judgment_scope),
            VerdictOverride.submission_id.in_(scope),
        )
        .order_by(VerdictOverride.created_at, VerdictOverride.id)
    )
    overrides_by_submission: dict[str, list[VerdictOverride]] = defaultdict(list)
    for override in overrides:
        overrides_by_submission[override.submission_id].append(override)
    users = {
        item.id: item
        for item in await session.scalars(
            select(User)
            .where(User.contest_id == contest.id)
            .options(load_only(User.id, User.fullname, User.username, User.role, User.contest_id))
        )
    }
    # Only names/IDs are read from global identities; never load password material.
    uberadmins = {
        item.id: item
        for item in await session.scalars(select(UberAdmin).options(load_only(UberAdmin.id, UberAdmin.username)))
    }
    limits = {
        item.id: item
        for item in await session.scalars(
            select(ProblemLimitChangeBatch).where(ProblemLimitChangeBatch.contest_id == contest.id)
        )
    }
    recovery = {
        item.id: item
        for item in await session.scalars(
            select(JudgmentRecoveryBatch).where(JudgmentRecoveryBatch.contest_id == contest.id)
        )
    }
    batch_rows = await session.execute(
        select(
            ProblemLimitChangeBatchSubmission.queued_judgment_id,
            ProblemLimitChangeBatchSubmission.batch_id,
        )
        .join(ProblemLimitChangeBatch)
        .where(
            ProblemLimitChangeBatch.contest_id == contest.id,
            ProblemLimitChangeBatchSubmission.queued_judgment_id.in_(judgment_scope),
        )
    )
    by_submission: dict[str, list[SubmissionJudgment]] = defaultdict(list)
    for judgment in judgments:
        set_committed_value(judgment, "audit_logs", audit_by_judgment[judgment.id])
        set_committed_value(judgment, "confirmations", confirmation_by_judgment[judgment.id])
        by_submission[judgment.submission_id].append(judgment)
    for submission in rows:
        set_committed_value(submission, "judgments", by_submission[submission.id])
        set_committed_value(submission, "overrides", overrides_by_submission[submission.id])
    fix_events = {
        event.id: event
        for event in await session.scalars(
            select(ContestEvent).where(
                ContestEvent.contest_id == contest.id,
                ContestEvent.kind == ContestEventKind.JUDGING_FIX_STARTED,
                ContestEvent.id.in_(
                    select(SubmissionJudgmentAudit.contest_event_id).where(
                        SubmissionJudgmentAudit.submission_id.in_(scope)
                    )
                ),
            )
        )
    }
    return HistoryData(
        rows,
        users,
        uberadmins,
        limits,
        recovery,
        {row.queued_judgment_id: row.batch_id for row in batch_rows if row.queued_judgment_id is not None},
        fix_events,
    )
