#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Visibility-filtered contest event projections for Web and Animator."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, case, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_event_payloads import ContestEventPayloadError, normalize_public_part
from shared.contest_events import (
    KIND_LABELS,
    PUBLIC_ACTOR_KINDS,
    PUBLIC_REASON_KINDS,
    REJUDGE_COMPLETION_KINDS,
    REJUDGE_KINDS,
    ContestEventKind,
    ContestEventReasonCategory,
    ContestEventVisibility,
    visibility_allowed,
)
from shared.db_schema import contest_events, problems

from .scoreboard_projection import ordinal_to_label

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PublicContestEvent:
    """Validated public data with no actor, team, submission or task identifiers."""

    id: str
    kind: ContestEventKind
    kind_label: str
    timestamp_seconds: int
    problem_letter: str | None
    problem_title: str | None
    reason_category: ContestEventReasonCategory | None
    reason: str | None
    actor_label: str | None
    public: dict[str, Any] = field(default_factory=dict)
    rejudge_start_id: str | None = None


def _project(row: Mapping[str, Any]) -> PublicContestEvent | None:
    """Apply the kind's policy and re-validate the stored public payload."""
    try:
        kind = ContestEventKind(row["kind"])
        visibility = ContestEventVisibility(row["visibility"])
        raw_category = row["reason_category"]
        reason_category = ContestEventReasonCategory(raw_category) if raw_category is not None else None
    except ValueError:
        logger.warning("Skipping contest event %s with invalid kind, visibility, or reason category", row["id"])
        return None
    if visibility is not ContestEventVisibility.PUBLIC or not visibility_allowed(kind, visibility):
        return None
    payload = row["payload"]
    if not isinstance(payload, dict) or not isinstance(payload.get("public", {}), dict):
        logger.warning("Skipping contest event %s whose payload is not an object", row["id"])
        return None
    try:
        public = normalize_public_part(kind, payload.get("public"))
    except ContestEventPayloadError:
        logger.warning("Skipping contest event %s whose public payload breaks its schema", row["id"])
        return None
    if kind is ContestEventKind.CONTEST_SETTINGS_CHANGED and not public.get("changes"):
        return None
    return PublicContestEvent(
        id=row["id"],
        kind=kind,
        kind_label=KIND_LABELS[kind],
        timestamp_seconds=row["timestamp_seconds"],
        problem_letter=ordinal_to_label(row["ordinal"]) if row["ordinal"] is not None else None,
        problem_title=row["title"],
        reason_category=reason_category,
        reason=row["reason"] if kind in PUBLIC_REASON_KINDS else None,
        actor_label=(row["source_actor"] or row["actor_label"]) if kind in PUBLIC_ACTOR_KINDS else None,
        public=public,
        rejudge_start_id=row["rejudge_start_id"],
    )


async def load_public_contest_events(
    session: AsyncSession,
    contest_id: str,
    *,
    kinds: Collection[ContestEventKind] | None = None,
    event_ids: Collection[str] | None = None,
) -> list[PublicContestEvent]:
    """Load public events in contest-time order, optionally filtered by kinds or IDs."""
    event = contest_events.c
    source = contest_events.alias("primary_event")
    query = (
        select(
            event.id,
            event.kind,
            event.visibility,
            event.timestamp_seconds,
            event.reason_category,
            event.reason,
            event.actor_label,
            event.payload,
            problems.c.ordinal,
            problems.c.title,
            source.c.actor_label.label("source_actor"),
            source.c.id.label("rejudge_start_id"),
        )
        .select_from(contest_events)
        .outerjoin(problems, and_(problems.c.id == event.problem_id, problems.c.contest_id == event.contest_id))
        .outerjoin(
            source,
            and_(
                source.c.id == event.caused_by_event_id,
                source.c.contest_id == event.contest_id,
                source.c.visibility == ContestEventVisibility.PUBLIC,
                source.c.kind.in_(REJUDGE_KINDS),
                event.kind.in_(REJUDGE_COMPLETION_KINDS),
            ),
        )
        .where(event.contest_id == contest_id, event.visibility == ContestEventVisibility.PUBLIC)
        # A zero-submission fix can start and complete at the same instant.
        .order_by(
            event.timestamp_seconds,
            event.created_at,
            case((event.kind.in_(REJUDGE_COMPLETION_KINDS), 1), else_=0),
            event.id,
        )
    )
    if kinds:
        query = query.where(event.kind.in_(kinds))
    if event_ids is not None:
        query = query.where(event.id.in_(event_ids))
    rows = (await session.execute(query)).mappings()
    return [projection for row in rows if (projection := _project(dict(row))) is not None]
