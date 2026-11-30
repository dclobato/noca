#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Task service DTOs and view helpers."""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass

from shared.enumerations import TaskType
from shared.services.lock_service import LockBatchResult
from web.models.contest import Task
from web.models.users import UberAdmin, User


@dataclass
class TaskView:
    """Role-scoped projection of a task."""

    id: str
    type: TaskType
    team_id: str
    staff_id: str | None
    problem_id: str | None
    finished_at: datetime.datetime | None
    finished_timestamp_seconds: int | None
    auto_concluded: bool
    acquired_at: datetime.datetime | None
    service_started_at: datetime.datetime | None
    source_size_bytes: int
    created_at: datetime.datetime
    created_timestamp_seconds: int
    acquired_by_me: bool
    is_first_balloon: bool = False
    balloon_revoked: bool = False


def to_view(task: Task, *, actor_id: str | None, revoked_delivery_type: TaskType | None = None) -> TaskView:
    """Project one task to its role-scoped DTO.

    ``acquired_at`` reflects a *live* lock only, and is left ``None`` here for
    ``merge_task_views`` to fill in -- it doubles as the "someone is working on
    this right now" signal the templates gate buttons on. ``service_started_at``
    is the persisted acquisition instant and carries no such meaning: it is set
    whenever the row was last acquired, whether or not that lock still exists.
    """
    staff_id = task.staff_id if task.finished_at is not None or task.balloon_revoked else None
    return TaskView(
        id=task.id,
        type=task.type,
        team_id=task.team_id,
        staff_id=staff_id,
        problem_id=task.problem_id,
        finished_at=task.finished_at,
        finished_timestamp_seconds=task.finished_timestamp_seconds,
        auto_concluded=task.auto_concluded,
        acquired_at=None,
        service_started_at=task.acquired_at,
        source_size_bytes=task.source_size_bytes,
        created_at=task.created_at,
        created_timestamp_seconds=task.created_timestamp_seconds,
        acquired_by_me=staff_id is not None and staff_id == actor_id,
        is_first_balloon=TaskType.FIRST_BALLOON in (task.type, revoked_delivery_type),
        balloon_revoked=task.balloon_revoked,
    )


def merge_task_views(
    tasks: Sequence[tuple[Task, TaskType | None]], *, actor: User | UberAdmin, lock_batch: LockBatchResult
) -> list[TaskView]:
    """Merge database task rows with lock state for UI consumption."""
    actor_id = None if isinstance(actor, UberAdmin) else actor.id
    views: list[TaskView] = []
    for task, revoked_delivery_type in tasks:
        view = to_view(task, actor_id=actor_id, revoked_delivery_type=revoked_delivery_type)
        if task.finished_at is not None:
            views.append(view)
            continue
        lock = lock_batch.locks_by_resource_id.get(task.id)
        if lock is None:
            views.append(view)
            continue
        view.staff_id = lock.holder_id
        view.acquired_at = lock.acquired_at
        view.acquired_by_me = actor_id is not None and lock.holder_id == actor_id
        views.append(view)
    return views
