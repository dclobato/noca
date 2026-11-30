#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The only live writer of the contest event log (#391).

Every action that changes a contest outside the normal flow calls
:func:`record_contest_event` (or a :class:`PendingContestEvent`) in its own
transaction, after its own checks succeed and before its commit. The writer adds and
flushes the row but never commits, so a rolled-back action leaves no event.

Nothing here imports route modules: services all over the Web import this writer, and
a route import would reopen the ``web.dependencies`` startup cycle.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self

from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_event_payloads import normalize_payload, settings_visibility
from shared.contest_events import (
    KIND_ALLOWED_VISIBILITY,
    MAX_REASON_CHARS,
    PRE_START_KINDS,
    ContestEventKind,
    ContestEventReasonCategory,
    ContestEventVisibility,
    ordinary_rejudge_covers,
)
from shared.timing import compute_timestamp_seconds
from web.models import Contest, ContestEvent, UberAdmin, User
from web.models.submission_invariants import CONTEST_EVENT_SESSION_KEY

SYSTEM_LABEL = "System"
_MAX_LABEL_CHARS = 320


def _aligned_now(start_time: datetime, now: datetime | None) -> datetime:
    """Return ``now`` (default: the current UTC time) in the same naive/aware kind as ``start_time``.

    Rows read back from SQLite are naive UTC, while PostgreSQL returns aware values.
    """
    current = now or datetime.now(UTC)
    if start_time.tzinfo is None and current.tzinfo is not None:
        return current.astimezone(UTC).replace(tzinfo=None)
    if start_time.tzinfo is not None and current.tzinfo is None:
        return current.replace(tzinfo=UTC)
    return current


def contest_has_started(contest: Contest, now: datetime | None = None) -> bool:
    """Return whether the contest's start time has been reached.

    Args:
        contest: The contest.
        now: The clock to compare with; defaults to the current UTC time.

    Returns:
        ``True`` from the start time on, including after the end.
    """
    return contest.start_time <= _aligned_now(contest.start_time, now)


def actor_label(actor: User | UberAdmin | None) -> str:
    """Snapshot the label shown for an event's actor.

    Contest users use the timeline export's ``Full Name (username)`` format; an
    UberAdmin is marked as such; no actor is the system.

    Args:
        actor: The acting contest user or UberAdmin, or ``None`` for the system.

    Returns:
        The label, at most 320 characters.
    """
    if actor is None:
        return SYSTEM_LABEL
    label = f"{actor.fullname} ({actor.username})"
    if isinstance(actor, UberAdmin):
        label += " — UberAdmin"
    return label[:_MAX_LABEL_CHARS]


def _default_visibility(kind: ContestEventKind, public: dict[str, Any]) -> ContestEventVisibility:
    if kind is ContestEventKind.CONTEST_SETTINGS_CHANGED:
        return settings_visibility(public)
    (only,) = KIND_ALLOWED_VISIBILITY[kind]
    return only


async def record_contest_event(
    session: AsyncSession,
    contest: Contest,
    kind: ContestEventKind,
    *,
    actor: User | UberAdmin | None,
    public: dict[str, Any] | None = None,
    staff: dict[str, Any] | None = None,
    reason_category: ContestEventReasonCategory | None = None,
    reason: str | None = None,
    problem_id: str | None = None,
    submission_id: str | None = None,
    team_id: str | None = None,
    task_id: str | None = None,
    clarification_id: str | None = None,
    caused_by: ContestEvent | None = None,
    now: datetime | None = None,
) -> ContestEvent | None:
    """Add one contest event to the session and flush it, without committing.

    The visibility follows the kind's fixed policy; a settings change is public
    exactly when its public part records a change.

    Args:
        session: The action's session; the caller commits.
        contest: The contest the event belongs to.
        kind: What happened.
        actor: Who did it, or ``None`` for the system.
        public: The public payload part (validated against the kind's schema).
        staff: The staff payload part (validated against the kind's schema).
        reason_category: Why, where a category applies.
        reason: Free-text reason, trimmed and bounded to 1000 characters.
        problem_id: Affected problem.
        submission_id: Affected submission.
        team_id: Affected team.
        task_id: Affected staff task.
        clarification_id: Related clarification.
        caused_by: The primary event a consequence event follows from.
        now: Event time; defaults to the current UTC time.

    Returns:
        The flushed event, or ``None`` when the contest has not started yet (only
        ``CONTEST_STARTED_EARLY`` is recorded at the start itself).

    Raises:
        ContestEventPayloadError: When the payload breaks the kind's schema.
    """
    moment = _aligned_now(contest.start_time, now)
    if kind not in PRE_START_KINDS and not contest_has_started(contest, moment):
        return None
    if kind is ContestEventKind.REJUDGE_COMPLETED and (
        caused_by is None
        or caused_by.contest_id != contest.id
        or problem_id is None
        or not ordinary_rejudge_covers(caused_by.kind, problem_id, caused_by.problem_id, caused_by.payload.get("staff"))
    ):
        raise ValueError("A rejudge completion requires an ordinary rejudge of the same contest and problem.")
    proposed = {"public": public or {}, "staff": staff or {}}
    visibility = _default_visibility(kind, proposed["public"])
    payload = normalize_payload(kind, visibility, proposed)
    trimmed = (reason or "").strip()
    event = ContestEvent(
        contest_id=contest.id,
        kind=kind.value,
        timestamp_seconds=compute_timestamp_seconds(contest.start_time, moment),
        created_at=moment,
        actor_user_id=actor.id if isinstance(actor, User) else None,
        actor_uberadmin_id=actor.id if isinstance(actor, UberAdmin) else None,
        actor_label=actor_label(actor),
        visibility=visibility.value,
        reason_category=reason_category.value if reason_category is not None else None,
        reason=trimmed[:MAX_REASON_CHARS] or None,
        problem_id=problem_id,
        submission_id=submission_id,
        team_id=team_id,
        task_id=task_id,
        clarification_id=clarification_id,
        caused_by_event_id=caused_by.id if caused_by is not None else None,
        payload=payload,
    )
    session.add(event)
    await session.flush()
    return event


def update_rejudge_announcements(event: ContestEvent, references: list[dict[str, str]]) -> None:
    """Link announcements before the start event's transaction commits."""
    first, *additional = references
    if additional:
        if event.kind != ContestEventKind.REJUDGE_RECOVERY_BATCH:
            raise ValueError("Only a recovery batch may announce multiple problems.")
        staff = {**event.payload["staff"], "additional_announcements": additional}
        event.payload = normalize_payload(
            ContestEventKind.REJUDGE_RECOVERY_BATCH,
            ContestEventVisibility(event.visibility),
            {"public": event.payload["public"], "staff": staff},
        )
    event.clarification_id = first["clarification_id"]


@contextmanager
def contest_event_scope(session: AsyncSession, event: ContestEvent | None) -> Iterator[None]:
    """Link the judgment transitions flushed inside the block to ``event``.

    The judgment audit hook reads the id from ``Session.info``. The caller must flush
    inside the block; the previous scope (if any) is restored on exit.

    Args:
        session: The action's session.
        event: The event being recorded, or ``None`` to leave transitions unlinked.
    """
    previous = session.info.get(CONTEST_EVENT_SESSION_KEY)
    if event is not None:
        session.info[CONTEST_EVENT_SESSION_KEY] = event.id
    try:
        yield
    finally:
        if previous is None:
            session.info.pop(CONTEST_EVENT_SESSION_KEY, None)
        else:
            session.info[CONTEST_EVENT_SESSION_KEY] = previous


class PendingContestEvent:
    """A primary event created lazily, once the action knows it changes something.

    Batch and rejudge writers open it as an async context manager and pass it down.
    :meth:`ensure` creates the event the first time an item actually changes (after
    that item's own checks), so a request that changes nothing writes nothing. While
    it is open with an event, the session carries the event id, so the judgment audit
    hook links the transitions this action causes. :meth:`finalize` replaces the
    payload with the final counts: a new dict, because a plain JSON column does not
    track in-place mutation.
    """

    def __init__(
        self,
        session: AsyncSession,
        contest: Contest,
        kind: ContestEventKind,
        *,
        actor: User | UberAdmin | None,
        **fields: Any,
    ) -> None:
        """Remember what to write; nothing is written yet.

        Args:
            session: The action's session.
            contest: The contest.
            kind: The primary event's kind.
            actor: Who acts.
            **fields: Further :func:`record_contest_event` keyword arguments.
        """
        self._session = session
        self._contest = contest
        self._kind = kind
        self._actor = actor
        self._fields = fields
        self._previous_scope: Any = None
        self.event: ContestEvent | None = None

    async def __aenter__(self) -> Self:
        self._previous_scope = self._session.info.get(CONTEST_EVENT_SESSION_KEY)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None and self.event is not None:
                # Flush inside the scope, so every transition this action caused is stamped.
                await self._session.flush()
        finally:
            if self._previous_scope is None:
                self._session.info.pop(CONTEST_EVENT_SESSION_KEY, None)
            else:
                self._session.info[CONTEST_EVENT_SESSION_KEY] = self._previous_scope

    async def ensure(self) -> ContestEvent | None:
        """Create the event on the first call and open its audit scope.

        Returns:
            The event, or ``None`` before the contest starts.
        """
        if self.event is None:
            self.event = await record_contest_event(
                self._session, self._contest, self._kind, actor=self._actor, **self._fields
            )
            if self.event is not None:
                self._session.info[CONTEST_EVENT_SESSION_KEY] = self.event.id
        return self.event

    def finalize(
        self,
        *,
        public: dict[str, Any] | None = None,
        staff: dict[str, Any] | None = None,
        problem_id: str | None = None,
    ) -> None:
        """Replace the payload (and optionally the problem) once the action's totals are known.

        Args:
            public: The final public part.
            staff: The final staff part.
            problem_id: The affected problem, when only known at the end.

        Raises:
            ContestEventPayloadError: When the final payload breaks the kind's schema.
        """
        if self.event is None:
            return
        visibility = ContestEventVisibility(self.event.visibility)
        self.event.payload = normalize_payload(self._kind, visibility, {"public": public or {}, "staff": staff or {}})
        if problem_id is not None:
            self.event.problem_id = problem_id
