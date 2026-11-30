#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Clarification, task, and boundary timeline event builders."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from shared.enumerations import TaskType
from web.models.clarification import Clarification
from web.models.contest import Contest, Task
from web.models.problem import Problem
from web.models.users import User

from .common import EventKind, TimelineEvent, actor_label, problem_ref, timestamp_or_fallback


def build_clarification_events(
    *,
    contest: Contest,
    clarifications: Sequence[Clarification],
    users_by_id: dict[str, User],
    problems_by_id: dict[str, Problem],
) -> list[TimelineEvent]:
    """Collect clarification, acquisition, and announcement events."""
    events: list[TimelineEvent] = []
    sequence = 0
    ordered = sorted(clarifications, key=lambda item: (item.created_timestamp_seconds, item.created_at, item.id))
    for clarification in ordered:
        is_general = clarification.problem_id is None
        problem = problems_by_id.get(clarification.problem_id or "")
        team = users_by_id.get(clarification.team_id or "")
        problem_reference = "the contest in general" if is_general else problem_ref(problem)
        # The typed discriminator, not the ``question`` placeholder: a team is free
        # to type the word "Announcement" into its own question.
        if clarification.is_announcement:
            events.append(
                TimelineEvent(
                    timestamp_seconds=clarification.created_timestamp_seconds,
                    created_at=clarification.created_at,
                    sequence=sequence,
                    actor=actor_label(team) if clarification.team_id else "System",
                    what=(
                        f"Judge publishes an announcement for {problem_reference}"
                        if clarification.team_id
                        else f"System publishes an announcement for {problem_reference}"
                    ),
                    kind=EventKind.ANNOUNCEMENT,
                )
            )
            sequence += 1
            continue

        events.append(
            TimelineEvent(
                timestamp_seconds=clarification.created_timestamp_seconds,
                created_at=clarification.created_at,
                sequence=sequence,
                actor=actor_label(team),
                what=f"Team asks for a clarification about {problem_reference}",
                kind=EventKind.CLARIFICATION_CREATED,
            )
        )
        sequence += 1

        judge = users_by_id.get(clarification.judge_id or "")
        # ``judge_id`` is only written when the clarification is answered, so an
        # acquired but still open clarification has no persisted holder to name.
        handler_actor = actor_label(judge) if clarification.answered_at is not None else "Judge"

        if clarification.acquired_at is not None:
            acquired_seconds = timestamp_or_fallback(
                contest,
                clarification.acquired_timestamp_seconds,
                clarification.acquired_at,
            )
            events.append(
                TimelineEvent(
                    timestamp_seconds=acquired_seconds,
                    created_at=clarification.acquired_at,
                    sequence=sequence,
                    actor=handler_actor,
                    what=f"Judge acquires a clarification about {problem_reference}",
                    kind=EventKind.CLARIFICATION_ACQUIRED,
                )
            )
            sequence += 1

        if clarification.answered_at is not None:
            answered_seconds = timestamp_or_fallback(
                contest,
                clarification.answered_timestamp_seconds,
                clarification.answered_at,
            )
            events.append(
                TimelineEvent(
                    timestamp_seconds=answered_seconds,
                    created_at=clarification.answered_at,
                    sequence=sequence,
                    actor=handler_actor,
                    what=f"Judge answers a clarification about {problem_reference}",
                    kind=EventKind.CLARIFICATION_ANSWERED,
                )
            )
            sequence += 1
    return events


def _task_phrases(task: Task, team_label: str, problem_reference: str) -> tuple[str, str]:
    """Return the ``(created_actor, sentence template)`` pair for one task type.

    The template carries a single ``{phase}`` placeholder so the issued,
    acquired and concluded rows of one task read as the same sentence.
    """
    match task.type:
        case TaskType.FIRST_BALLOON:
            return "System", f"First balloon task {{phase}} for {team_label} on {problem_reference}"
        case TaskType.BALLOON:
            return "System", f"Balloon task {{phase}} for {team_label} on {problem_reference}"
        case TaskType.REVOKE_BALLOON:
            return "System", f"Balloon revocation task {{phase}} for {team_label} on {problem_reference}"
        case TaskType.PRINT:
            return team_label, f"Print task {{phase}} for {problem_reference}"
        case TaskType.SOS:
            return team_label, "SOS task {phase}"


def build_task_events(
    *,
    contest: Contest,
    tasks: list[Task],
    users_by_id: dict[str, User],
    problems_by_id: dict[str, Problem],
) -> list[TimelineEvent]:
    """Collect task issue/acquisition/completion events."""
    events: list[TimelineEvent] = []
    sequence = 0
    ordered = sorted(tasks, key=lambda item: (item.created_timestamp_seconds, item.created_at, item.id))
    for task in ordered:
        team = users_by_id.get(task.team_id)
        staff = users_by_id.get(task.staff_id or "")
        problem = problems_by_id.get(task.problem_id or "")
        problem_reference = problem_ref(problem) if task.problem_id is not None else "team help request"
        created_actor, template = _task_phrases(task, actor_label(team), problem_reference)
        # Keep open-task attribution generic. A persisted balloon handler may
        # have let the lock expire or released it before someone else finished.
        handler_actor = actor_label(staff) if task.finished_at is not None else "Staff"

        events.append(
            TimelineEvent(
                timestamp_seconds=task.created_timestamp_seconds,
                created_at=task.created_at,
                sequence=sequence,
                actor=created_actor,
                what=template.format(phase="issued"),
                kind=(
                    EventKind.BALLOON_ISSUED
                    if task.type in (TaskType.BALLOON, TaskType.FIRST_BALLOON)
                    else EventKind.TASK_CREATED
                ),
            )
        )
        sequence += 1

        if task.acquired_at is not None:
            acquired_seconds = timestamp_or_fallback(contest, task.acquired_timestamp_seconds, task.acquired_at)
            events.append(
                TimelineEvent(
                    timestamp_seconds=acquired_seconds,
                    created_at=task.acquired_at,
                    sequence=sequence,
                    actor=handler_actor,
                    what=template.format(phase="acquired"),
                    kind=EventKind.TASK_ACQUIRED,
                )
            )
            sequence += 1

        if task.finished_at is not None:
            finished_seconds = timestamp_or_fallback(contest, task.finished_timestamp_seconds, task.finished_at)
            events.append(
                TimelineEvent(
                    timestamp_seconds=finished_seconds,
                    created_at=task.finished_at,
                    sequence=sequence,
                    actor=handler_actor,
                    what=template.format(phase="concluded"),
                    kind=EventKind.TASK_FINISHED,
                )
            )
            sequence += 1

    return events


def contest_boundary_events(contest: Contest) -> list[TimelineEvent]:
    """Build contest lifecycle boundary events from contest metadata."""
    start = contest.start_time
    return [
        TimelineEvent(
            timestamp_seconds=0,
            created_at=start,
            sequence=0,
            actor="System",
            what="Contest starts",
            kind=EventKind.CONTEST_START,
        ),
        TimelineEvent(
            timestamp_seconds=contest.stop_updating_scoreboard * 60,
            created_at=start + timedelta(minutes=contest.stop_updating_scoreboard),
            sequence=1,
            actor="System",
            what="Scoreboard stops updating",
            kind=EventKind.SCOREBOARD_STOP,
        ),
        TimelineEvent(
            timestamp_seconds=contest.stop_answers_after * 60,
            created_at=start + timedelta(minutes=contest.stop_answers_after),
            sequence=2,
            actor="System",
            what="Answers stop being issued",
            kind=EventKind.ANSWERS_STOP,
        ),
        TimelineEvent(
            timestamp_seconds=contest.duration_minutes * 60,
            created_at=contest.end_time,
            sequence=3,
            actor="System",
            what="Contest ends",
            kind=EventKind.CONTEST_END,
        ),
    ]
