#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Submission judging history builders."""

from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, RoleEnum
from web.models import Contest, Submission, UberAdmin, User

from .history_data import HistoryData, load_history_data
from .rejudge_history import rejudge_history_entries
from .types import JudgingHistoryEntry, JudgingHistoryResponse

# The dispatch audit message written by `autojudge/db/_judgment.py`. The worker
# name has no column of its own, so it is read back from this text.
_DISPATCH_MESSAGE = re.compile(r"Worker (?P<worker>\S+) dispatched judgment")


def _dispatch_worker(message: str | None) -> str | None:
    """Return the worker name of a dispatch audit message, if it is one.

    Args:
        message: The audit row's free-text message.

    Returns:
        The worker name, or ``None`` for any other message.
    """
    match = _DISPATCH_MESSAGE.fullmatch(message or "")
    return match["worker"] if match else None


async def get_judging_history(
    session: AsyncSession,
    submission_id: str,
    requesting_user: UberAdmin | User,
    contest: Contest,
) -> JudgingHistoryResponse:
    """Build the judging history for one submission."""
    data = await load_history_data(session, contest, submission_id)
    if not data.submissions:
        raise HTTPException(status_code=404)
    submission = data.submissions[0]

    if isinstance(requesting_user, User) and requesting_user.role == RoleEnum.TEAM:
        raise HTTPException(status_code=403)
    if not isinstance(requesting_user, UberAdmin) and requesting_user.role not in {
        RoleEnum.JUDGE,
        RoleEnum.ADMIN,
        RoleEnum.STAFF,
    }:
        raise HTTPException(status_code=403)

    return compose_judging_history(submission, contest, data)


def compose_judging_history(submission: Submission, contest: Contest, data: HistoryData) -> JudgingHistoryResponse:
    """Interpret preloaded history once for both review pages and bulk reports."""
    rejudges = rejudge_history_entries(submission, contest, data)
    entries: list[JudgingHistoryEntry] = list(rejudges.values())
    override_match_keys = {(override.judgment_id, override.new_verdict) for override in submission.overrides}

    for judgment in submission.judgments:
        for audit in judgment.audit_logs:
            if audit.event_type == "REJUDGE_REQUESTED":
                continue  # Already represented by the enriched request entry.
            if audit.event_type == "created" and judgment.id in rejudges:
                continue  # The hook creation is the same request, not a second event.
            if audit.event_type == "OPERATIONAL_HOLD":
                # Not a status or verdict change, so the rules below would drop it, yet it
                # is exactly what staff need to see: the judge gave up and awaits them.
                entries.append(
                    JudgingHistoryEntry(
                        judgment_id=UUID(audit.judgment_id),
                        status=audit.to_status or audit.from_status or judgment.status,
                        verdict=None,
                        kind="hold",
                        actor_id=None,
                        actor_display=None,
                        timestamp=audit.created_at,
                        timestamp_seconds=audit.timestamp_seconds,
                        reason=audit.message,
                    )
                )
                continue
            verdict_changed = audit.from_verdict != audit.to_verdict
            if audit.event_type != "created" and not verdict_changed and audit.from_status == audit.to_status:
                continue
            if (
                audit.event_type == "updated"
                and audit.from_status == audit.to_status
                and (audit.judgment_id, audit.to_verdict) in override_match_keys
            ):
                continue
            if (
                audit.event_source == "model_hook"
                and audit.from_status == JudgmentStatus.DONE
                and audit.to_status == JudgmentStatus.DONE
                and audit.from_verdict is None
                and audit.to_verdict is not None
            ):
                continue
            if audit.to_status is None:
                continue

            kind: Literal["auto", "rejudge", "override", "confirmation", "chief_confirmation"]
            if audit.event_type == "created":
                kind = "auto"
                actor_id = None
            elif audit.event_source == "WEB" and audit.event_type == "REJUDGE_REQUESTED":
                kind = "rejudge"
                actor_id = UUID(audit.actor_user_id) if audit.actor_user_id else None
            else:
                kind = "auto"
                actor_id = None

            verdict = audit.to_verdict if audit.to_verdict is not None else audit.from_verdict
            entries.append(
                JudgingHistoryEntry(
                    judgment_id=UUID(audit.judgment_id),
                    status=audit.to_status,
                    verdict=verdict,
                    kind=kind,
                    actor_id=actor_id,
                    actor_display=data.user_name(audit.actor_user_id),
                    timestamp=audit.created_at,
                    timestamp_seconds=audit.timestamp_seconds,
                    reason=audit.message,
                    worker_name=_dispatch_worker(audit.message),
                )
            )

        for confirmation in judgment.confirmations:
            entries.append(
                JudgingHistoryEntry(
                    judgment_id=UUID(confirmation.judgment_id),
                    status=JudgmentStatus.DONE,
                    verdict=confirmation.confirmed_verdict,
                    kind="chief_confirmation" if confirmation.is_chief_confirmation else "confirmation",
                    actor_id=UUID(confirmation.judge_id),
                    actor_display=data.user_name(confirmation.judge_id),
                    timestamp=confirmation.created_at,
                    timestamp_seconds=confirmation.timestamp_seconds,
                    reason=None,
                )
            )

    for override in submission.overrides:
        entries.append(
            JudgingHistoryEntry(
                judgment_id=UUID(override.judgment_id),
                status=JudgmentStatus.DONE,
                verdict=override.new_verdict,
                kind="override",
                actor_id=UUID(override.overridden_by),
                actor_display=data.user_name(override.overridden_by),
                timestamp=override.created_at,
                timestamp_seconds=override.timestamp_seconds,
                reason=override.reason,
            )
        )

    entries.sort(key=lambda entry: entry.timestamp.replace(tzinfo=None), reverse=True)
    return JudgingHistoryResponse(submission_id=UUID(submission.id), entries=entries)
