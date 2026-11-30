#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Enrich explicit and legacy rejudge history without inventing requesters."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from shared.enumerations import JudgmentStatus
from web.models import Contest, Submission

from .history_data import HistoryData
from .types import JudgingHistoryEntry

_Origin = Literal["individual", "limit_change_batch", "failure_recovery_batch", "judging_fix"]
_KNOWN_ORIGINS: dict[str, _Origin] = {
    "individual": "individual",
    "limit_change_batch": "limit_change_batch",
    "failure_recovery_batch": "failure_recovery_batch",
}


def rejudge_history_entries(
    submission: Submission,
    contest: Contest,
    data: HistoryData,
) -> dict[str, JudgingHistoryEntry]:
    """Interpret requests from preloaded audits, keeping creators and requesters separate."""
    judgments = sorted(submission.judgments, key=lambda item: (item.created_at.replace(tzinfo=None), item.id))
    requests = {
        audit.judgment_id: audit
        for judgment in judgments
        for audit in judgment.audit_logs
        if audit.event_type == "REJUDGE_REQUESTED"
    }
    entries: dict[str, JudgingHistoryEntry] = {}
    for position, judgment in enumerate(judgments):
        audit = requests.get(judgment.id)
        previous = judgments[position - 1] if position else None
        legacy = audit is None and previous is not None and previous.status == JudgmentStatus.SUPERSEDED
        if audit is None and not legacy:
            continue
        batch_id = audit.source_batch_id if audit else data.batch_by_judgment.get(judgment.id)
        batch = data.limit_batches.get(batch_id) if batch_id else None
        actor_id = (audit.actor_user_id or audit.actor_uberadmin_id) if audit else None
        actor_type: Literal["user", "uberadmin"] | None = (
            ("user" if audit.actor_user_id else "uberadmin" if audit.actor_uberadmin_id else None) if audit else None
        )
        display = (
            (data.user_name(actor_id) if actor_type == "user" else data.uberadmin_name(actor_id)) if actor_id else None
        )
        creator = None
        if batch is not None:
            creator = data.user_name(batch.triggered_by_user_id) or data.uberadmin_name(batch.triggered_by_uberadmin_id)
        recovery = data.recovery_batches.get(audit.recovery_batch_id or "") if audit else None
        if recovery is not None:
            creator = data.user_name(recovery.actor_user_id) or data.uberadmin_name(recovery.actor_uberadmin_id)
        actor = data.users.get(actor_id or "") if actor_type == "user" else None
        actor_role = ("chief judge" if actor.id == contest.chief_judge_id else actor.role.value) if actor else None
        if actor_type == "uberadmin":
            actor_role = "UBERADMIN" if actor_id in data.uberadmins else None
        related_id = audit.related_judgment_id if audit else previous.id if previous else None
        raw_origin = audit.request_origin if audit else "limit_change_batch" if batch else None
        fix = data.fix_events.get(audit.contest_event_id or "") if audit else None
        origin: _Origin | None = "judging_fix" if fix else _KNOWN_ORIGINS.get(raw_origin or "")
        if fix is not None and display is None:
            display = fix.actor_label
        entries[judgment.id] = JudgingHistoryEntry(
            judgment_id=UUID(judgment.id),
            status=JudgmentStatus.QUEUED,
            verdict=None,
            kind="rejudge",
            actor_id=UUID(actor_id) if actor_id else None,
            actor_display=display,
            actor_type=actor_type,
            actor_role=actor_role,
            reason=audit.message if audit else None,
            timestamp=audit.created_at if audit else judgment.created_at,
            timestamp_seconds=audit.timestamp_seconds if audit else judgment.timestamp_seconds,
            related_judgment_id=UUID(related_id) if related_id else None,
            source_batch_id=UUID(batch_id) if batch_id else None,
            recovery_batch_id=UUID(audit.recovery_batch_id) if audit and audit.recovery_batch_id else None,
            request_origin=origin,
            batch_creator_display=creator,
            legacy=legacy,
        )
    return entries
