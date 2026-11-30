#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Lifecycle operations for contest tasks."""

from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from shared.db_datetime import as_utc
from shared.enumerations import RoleEnum, TaskType
from shared.services.lock_service import (
    LockClient,
    acquire_lock,
    force_release_lock,
    get_lock,
    release_lock,
)
from shared.timing import compute_timestamp_seconds
from web.models._base import _utcnow
from web.models.contest import Contest, Task
from web.models.problem import Problem
from web.models.users import UberAdmin, User
from web.services.rate_limit_service import (
    check_open_sos_task_limit,
    check_print_task_rate_limit,
    check_sos_task_rate_limit,
)

from .errors import (
    ContestNotRunningError,
    DuplicatePrintTaskError,
    ForbiddenTaskActionError,
    OpenSosTaskLimitError,
    PrintRequestsDisabledError,
    TaskAlreadyAcquiredError,
    TaskAlreadyFinishedError,
    TaskLockUnavailableError,
    TaskNotAcquiredByActorError,
    TaskRateLimitError,
)
from .permissions import can_force_release_tasks, can_handle_tasks

_EMPTY_SOURCE_HASH = hashlib.sha256(b"").hexdigest()
_BALLOON_DELIVERIES = (TaskType.BALLOON, TaskType.FIRST_BALLOON)


async def create_sos_task(
    session: AsyncSession,
    contest: Contest,
    actor: User,
    *,
    rate_limit_window_seconds: int = 600,
    rate_limit_max_tasks: int = 5,
    max_open_tasks: int = 3,
) -> Task:
    """Create a new SOS task on behalf of a team.

    The two throttles run after the role gate, so staff, judges, and admins never
    reach them: they cannot create SOS tasks at all.

    Args:
        session: Active database session.
        contest: Contest the task belongs to.
        actor: Team requesting help.
        rate_limit_window_seconds: Rolling window for the per-team SOS budget.
        rate_limit_max_tasks: SOS tasks allowed in that window; 0 disables the rule.
        max_open_tasks: Unfinished SOS tasks the team may hold; 0 disables the rule.

    Returns:
        The created task.

    Raises:
        ContestNotRunningError: If the contest is not running.
        ForbiddenTaskActionError: If the actor is not a team.
        OpenSosTaskLimitError: If the team already holds ``max_open_tasks`` open SOS tasks.
        TaskRateLimitError: If the team exceeded ``rate_limit_max_tasks`` in the window.
    """
    if not contest.is_running:
        raise ContestNotRunningError("Tasks can only be created while the contest is running.")
    if actor.role != RoleEnum.TEAM:
        raise ForbiddenTaskActionError("Only team members may create SOS tasks.")

    # The open-count rule comes first: waiting does not release it, so it is the
    # more actionable of the two refusals when a team trips both.
    open_allowed, open_count = await check_open_sos_task_limit(session, actor.id, max_open_tasks)
    if not open_allowed:
        raise OpenSosTaskLimitError("Too many open SOS requests.", open_count=open_count, limit=max_open_tasks)
    allowed, next_allowed_at = await check_sos_task_rate_limit(
        session, actor.id, rate_limit_window_seconds, rate_limit_max_tasks
    )
    if not allowed:
        assert next_allowed_at is not None
        raise TaskRateLimitError("SOS request limit reached.", next_allowed_at=next_allowed_at)

    now = _utcnow()
    task = Task(
        team_id=actor.id,
        type=TaskType.SOS,
        problem_id=None,
        source_code="",
        source_hash=_EMPTY_SOURCE_HASH,
        source_size_bytes=0,
        created_at=now,
        created_timestamp_seconds=compute_timestamp_seconds(contest.start_time, now),
    )
    session.add(task)
    await session.flush()
    return task


async def create_print_task(
    session: AsyncSession,
    contest: Contest,
    actor: User,
    *,
    problem_id: str,
    source_code: str,
    rate_limit_window_seconds: int = 600,
    rate_limit_max_tasks: int = 10,
) -> Task:
    """Create a PRINT task for a team.

    Args:
        session: Active database session.
        contest: Contest the task belongs to.
        actor: Team requesting the printout.
        problem_id: Problem whose source is printed.
        source_code: The source to print.
        rate_limit_window_seconds: Rolling window for the per-team print budget.
        rate_limit_max_tasks: Print tasks allowed in that window; 0 disables the rule.

    Returns:
        The created task.

    Raises:
        ContestNotRunningError: If the contest is not running.
        ForbiddenTaskActionError: If the actor is not a team.
        PrintRequestsDisabledError: If the contest disabled print requests.
        DuplicatePrintTaskError: If an identical unfinished print task exists.
        TaskRateLimitError: If the team exceeded ``rate_limit_max_tasks`` in the window.
        ValueError: If the problem is not in the contest or the source is too large.
    """
    if not contest.is_running:
        raise ContestNotRunningError("Tasks can only be created while the contest is running.")
    if actor.role != RoleEnum.TEAM:
        raise ForbiddenTaskActionError("Only team members may create print tasks.")
    if not contest.allow_print_requests:
        raise PrintRequestsDisabledError("Print requests are disabled for this contest.")

    result = await session.execute(select(Problem).where(Problem.id == problem_id, Problem.contest_id == contest.id))
    if result.scalar_one_or_none() is None:
        raise ValueError(f"Problem '{problem_id}' not found in contest '{contest.id}'.")

    encoded = source_code.encode()
    if contest.max_problem_file_size_bytes > 0 and len(encoded) > contest.max_problem_file_size_bytes:
        raise ValueError(
            f"Source code size ({len(encoded)} bytes) exceeds the contest limit "
            f"({contest.max_problem_file_size_bytes} bytes)."
        )

    source_hash = hashlib.sha256(encoded).hexdigest()
    duplicate = await session.execute(
        select(Task).where(
            Task.type == TaskType.PRINT,
            Task.team_id == actor.id,
            Task.problem_id == problem_id,
            Task.source_hash == source_hash,
            Task.finished_at.is_(None),
        )
    )
    if duplicate.scalar_one_or_none() is not None:
        raise DuplicatePrintTaskError("A pending print task for this source code already exists.")

    # After the dedup check: a duplicate writes nothing and carries its own,
    # more specific message, so it must not be masked by the throttle.
    allowed, next_allowed_at = await check_print_task_rate_limit(
        session, actor.id, rate_limit_window_seconds, rate_limit_max_tasks
    )
    if not allowed:
        assert next_allowed_at is not None
        raise TaskRateLimitError("Print request limit reached.", next_allowed_at=next_allowed_at)

    now = _utcnow()
    task = Task(
        team_id=actor.id,
        type=TaskType.PRINT,
        problem_id=problem_id,
        source_code=source_code,
        source_hash=source_hash,
        source_size_bytes=len(encoded),
        created_at=now,
        created_timestamp_seconds=compute_timestamp_seconds(contest.start_time, now),
    )
    session.add(task)
    await session.flush()
    return task


async def create_balloon_task(
    session: AsyncSession,
    *,
    contest: Contest,
    problem_id: str,
    team_id: str,
    task_type: TaskType = TaskType.BALLOON,
) -> Task:
    """Create a balloon delivery task triggered by an accepted judgment."""
    now = _utcnow()
    task = Task(
        team_id=team_id,
        type=task_type,
        problem_id=problem_id,
        source_code="",
        source_hash=_EMPTY_SOURCE_HASH,
        source_size_bytes=0,
        created_at=now,
        created_timestamp_seconds=compute_timestamp_seconds(contest.start_time, now),
    )
    session.add(task)
    await session.flush()
    return task


async def _lock_current_task(session: AsyncSession, task: Task, *, allow_revoked_delivery: bool = False) -> None:
    """Serialize staff actions with revocation and re-read the task after waiting."""
    locked = await session.scalar(
        select(Task).where(Task.id == task.id).with_for_update().execution_options(populate_existing=True)
    )
    if locked is None or (
        locked.balloon_revoked and not (allow_revoked_delivery and locked.type in _BALLOON_DELIVERIES)
    ):
        raise TaskAlreadyFinishedError("This task has been withdrawn.")
    if task.acquired_at is not None:
        set_committed_value(task, "acquired_at", as_utc(task.acquired_at))


async def acquire_task(
    session: AsyncSession,
    contest: Contest,
    actor: User,
    task: Task,
    lock_client: LockClient,
) -> Task:
    """Acquire a task lock so a staff member, admin or the chief judge may handle it."""
    await _lock_current_task(session, task)
    if not contest.is_running:
        raise ContestNotRunningError("Tasks can only be acquired while the contest is running.")
    if not can_handle_tasks(actor, contest):
        raise ForbiddenTaskActionError("Only staff members, admins and the chief judge may acquire tasks.")
    if task.finished_at is not None:
        raise TaskAlreadyFinishedError("This task has already been finished.")

    timeout_minutes = contest.tasks_timeout_minutes
    ttl_seconds = contest.remaining_time_seconds if timeout_minutes == 0 else timeout_minutes * 60
    acquired = await acquire_lock(
        lock_client,
        kind="task",
        contest_id=contest.id,
        resource_id=task.id,
        holder_id=actor.id,
        holder_role=actor.role.value,
        ttl_seconds=ttl_seconds,
    )
    if acquired is None:
        raise TaskLockUnavailableError("Task locks are currently unavailable.")
    if not acquired:
        raise TaskAlreadyAcquiredError("This task is already acquired by another staff member.")

    now = _utcnow()
    task.acquired_at = now
    task.acquired_timestamp_seconds = compute_timestamp_seconds(contest.start_time, now)
    if task.type in _BALLOON_DELIVERIES:
        task.staff_id = actor.id
    await session.flush()
    return task


async def release_task(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    task: Task,
    lock_client: LockClient,
) -> Task:
    """Release a handler's lock on a task without finishing it."""
    await _lock_current_task(session, task)
    if task.type == TaskType.REVOKE_BALLOON and not contest.is_running:
        raise ContestNotRunningError("Retrievals can only be released while the contest is running.")
    can_force = can_force_release_tasks(actor)
    if not can_force and not can_handle_tasks(actor, contest):
        raise ForbiddenTaskActionError("Only staff members, admins and the chief judge may release task locks.")

    lock = await get_lock(lock_client, kind="task", contest_id=contest.id, resource_id=task.id)
    if lock is None and not can_force:
        raise TaskNotAcquiredByActorError("You do not hold the lock on this task.")

    if lock is not None and can_force:
        await force_release_lock(lock_client, kind="task", contest_id=contest.id, resource_id=task.id)
    elif lock is not None:
        if lock.holder_id != actor.id:
            raise TaskNotAcquiredByActorError("You do not hold the lock on this task.")
        await release_lock(lock_client, kind="task", contest_id=contest.id, resource_id=task.id, holder_id=actor.id)
    if task.type in _BALLOON_DELIVERIES and task.finished_at is None:
        task.staff_id = None
    return task


async def finish_task(
    session: AsyncSession,
    contest: Contest,
    actor: User,
    task: Task,
    lock_client: LockClient,
) -> Task:
    """Finish an active task or record a delivery its handler already made before revocation."""
    await _lock_current_task(session, task, allow_revoked_delivery=True)
    if not contest.is_running and not task.balloon_revoked:
        raise ContestNotRunningError("Tasks can only be finished while the contest is running.")
    if not can_handle_tasks(actor, contest):
        raise ForbiddenTaskActionError("Only staff members, admins and the chief judge may finish tasks.")
    if task.finished_at is not None:
        raise TaskAlreadyFinishedError("This task has already been finished.")

    lock = await get_lock(lock_client, kind="task", contest_id=contest.id, resource_id=task.id)
    if lock is not None and lock.holder_id != actor.id:
        raise TaskNotAcquiredByActorError("You must acquire this task before finishing it.")
    if lock is None:
        if task.balloon_revoked and task.staff_id != actor.id:
            raise TaskNotAcquiredByActorError("Only the assigned handler can record this revoked delivery.")
        if not task.balloon_revoked and getattr(lock_client, "is_available", True):
            raise TaskNotAcquiredByActorError("You must acquire this task before finishing it.")

    now = _utcnow()
    task.staff_id = actor.id
    task.finished_at = now
    task.finished_timestamp_seconds = compute_timestamp_seconds(contest.start_time, now)
    await session.flush()
    if lock is not None:
        await release_lock(
            lock_client,
            kind="task",
            contest_id=contest.id,
            resource_id=task.id,
            holder_id=actor.id,
        )
    return task
