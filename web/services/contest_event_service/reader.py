#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Readers of the contest event log (#391).

Two audiences, chosen explicitly and failing closed:

* ``"staff"`` returns full rows. Only callers behind a contest-staff role check may
  ask for it (the Contest events report).
* ``"public"`` returns :class:`PublicContestEvent` projections of public rows. A row is
  projected only when its kind admits public visibility, and only its re-validated
  public payload part, a public reason and a public actor label leave the reader.
  Teams, submissions and the staff part never do. #392 builds on this projection.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from shared.services.contest_public_events import PublicContestEvent, load_public_contest_events
from web.models import Contest, ContestEvent

Audience = Literal["staff", "public"]


def event_problem_ids(event: ContestEvent) -> set[str]:
    """Return every problem an event concerns: its column, or a recovery batch's problems.

    Args:
        event: A stored event.

    Returns:
        The problem ids, possibly empty.
    """
    ids = {event.problem_id} if event.problem_id else set()
    staff = _part(event, "staff")
    problem_ids = staff.get("problem_ids")
    if isinstance(problem_ids, list):
        ids.update(str(problem_id) for problem_id in problem_ids)
    return ids


def _part(event: ContestEvent, name: str) -> dict[str, Any]:
    """Return one payload part, or ``{}`` when the stored JSON is not the expected objects."""
    payload = event.payload
    part = payload.get(name) if isinstance(payload, dict) else None
    return part if isinstance(part, dict) else {}


async def _load(
    session: AsyncSession,
    contest: Contest,
    kinds: Collection[ContestEventKind] | None,
    problem_id: str | None,
) -> list[ContestEvent]:
    query = select(ContestEvent).where(ContestEvent.contest_id == contest.id)
    if kinds:
        query = query.where(ContestEvent.kind.in_([kind.value for kind in kinds]))
    query = query.order_by(ContestEvent.timestamp_seconds, ContestEvent.created_at, ContestEvent.id)
    events = list((await session.execute(query)).scalars().all())
    if problem_id is not None:
        # Low volume per contest; filtering here also covers recovery batches' problem lists.
        events = [event for event in events if problem_id in event_problem_ids(event)]
    return events


async def list_staff_events(
    session: AsyncSession,
    contest: Contest,
    *,
    kinds: Collection[ContestEventKind] | None = None,
    problem_id: str | None = None,
) -> list[ContestEvent]:
    """Return every event of the contest, staff-only ones included, in time order.

    Args:
        session: Database session.
        contest: The contest.
        kinds: Restrict to these kinds; all when empty.
        problem_id: Restrict to events concerning this problem.

    Returns:
        The full rows. Callers must already have checked a contest-staff role.
    """
    return await _load(session, contest, kinds, problem_id)


async def list_public_events(
    session: AsyncSession,
    contest: Contest,
    *,
    kinds: Collection[ContestEventKind] | None = None,
    problem_id: str | None = None,
) -> list[PublicContestEvent]:
    """Return the public projection of the contest's public events, in time order.

    Args:
        session: Database session.
        contest: The contest.
        kinds: Restrict to these kinds; all when empty.
        problem_id: Restrict to events concerning this problem.

    Returns:
        Projections only. A row that is not public, whose kind may not be public, or
        whose stored public part fails its schema is left out (and logged).
    """
    event_ids = None
    if problem_id is not None:
        events = await _load(session, contest, kinds, problem_id)
        event_ids = [event.id for event in events]
    return await load_public_contest_events(session, contest.id, kinds=kinds, event_ids=event_ids)


async def list_contest_events(
    session: AsyncSession,
    contest: Contest,
    *,
    audience: Audience,
    kinds: Collection[ContestEventKind] | None = None,
    problem_id: str | None = None,
) -> list[ContestEvent] | list[PublicContestEvent]:
    """Dispatch to the reader for ``audience``, refusing any other value.

    Args:
        session: Database session.
        contest: The contest.
        audience: ``"staff"`` or ``"public"``.
        kinds: Restrict to these kinds.
        problem_id: Restrict to events concerning this problem.

    Returns:
        Full rows for staff, projections for the public.

    Raises:
        ValueError: For any other audience.
    """
    if audience == "staff":
        return await list_staff_events(session, contest, kinds=kinds, problem_id=problem_id)
    if audience == "public":
        return await list_public_events(session, contest, kinds=kinds, problem_id=problem_id)
    raise ValueError(f"Unknown contest event audience: {audience!r}")
