#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Read/query helpers for contest tasks."""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload

from shared.enumerations import RoleEnum, TaskType
from shared.services.lock_service import LockClient, get_locks
from web.models.contest import Contest, Task
from web.models.problem import Problem
from web.models.users import UberAdmin, User

from .errors import ForbiddenTaskActionError
from .permissions import can_view_tasks
from .views import TaskView, merge_task_views


def task_belongs_to_contest_via_team(contest: Contest, task_alias: type[Task]) -> Any:
    """Return a clause that ties a NULL-problem task to the contest through its team."""
    from web.models.users import User as UserModel

    return (
        select(UserModel.id)
        .where(
            UserModel.id == task_alias.team_id,
            UserModel.contest_id == contest.id,
        )
        .exists()
    )


async def get_task(
    session: AsyncSession,
    contest: Contest,
    task_id: str,
) -> Task | None:
    """Fetch a single task scoped to the given contest."""
    result = await session.execute(
        select(Task)
        .outerjoin(Problem, Task.problem_id == Problem.id)
        .where(
            Task.id == task_id,
            or_(
                Problem.contest_id == contest.id,
                and_(Task.problem_id.is_(None), task_belongs_to_contest_via_team(contest, Task)),
            ),
        )
    )
    return result.scalar_one_or_none()


async def get_task_with_details(
    session: AsyncSession,
    contest: Contest,
    task_id: str,
) -> Task | None:
    """Fetch a contest-scoped task with printout relationships loaded.

    Args:
        session: Active database session.
        contest: Contest that must own the task.
        task_id: Task identifier.

    Returns:
        The task with its team, site, problem, and finished-task staff member,
        or ``None`` when the task does not belong to the contest.
    """
    result = await session.execute(
        select(Task)
        .outerjoin(Problem, Task.problem_id == Problem.id)
        .options(
            joinedload(Task.team).joinedload(User.site),
            joinedload(Task.problem),
            joinedload(Task.staff),
        )
        .where(
            Task.id == task_id,
            or_(
                Problem.contest_id == contest.id,
                and_(Task.problem_id.is_(None), task_belongs_to_contest_via_team(contest, Task)),
            ),
        )
    )
    return result.scalar_one_or_none()


async def list_tasks(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    lock_client: LockClient,
) -> tuple[list[TaskView], bool]:
    """Return tasks visible to the given actor."""
    from web.models.users import User as UserModel

    delivery = aliased(Task)
    retrieved_type = (
        select(delivery.type).where(delivery.id == Task.retrieval_delivery_id).correlate(Task).scalar_subquery()
    )
    base_stmt = (
        select(Task, retrieved_type)
        .outerjoin(Problem, Task.problem_id == Problem.id)
        .outerjoin(UserModel, Task.team_id == UserModel.id)
        .where(
            or_(
                Problem.contest_id == contest.id,
                and_(Task.problem_id.is_(None), UserModel.contest_id == contest.id),
            )
        )
        .order_by(Task.created_at.asc())
    )

    if not can_view_tasks(actor, contest):
        raise ForbiddenTaskActionError("Your role does not have permission to list tasks.")

    if isinstance(actor, UberAdmin) or actor.role != RoleEnum.TEAM:
        stmt = base_stmt.where(
            or_(Task.balloon_revoked.is_(False), Task.type.in_((TaskType.BALLOON, TaskType.FIRST_BALLOON)))
        )
    else:
        stmt = base_stmt.where(
            Task.team_id == actor.id, Task.type != TaskType.REVOKE_BALLOON, Task.balloon_revoked.is_(False)
        )

    result = await session.execute(stmt)
    tasks = list(result.tuples().all())
    lock_batch = await get_locks(
        lock_client,
        kind="task",
        contest_id=contest.id,
        resource_ids=[task.id for task, _ in tasks],
    )
    return merge_task_views(tasks, actor=actor, lock_batch=lock_batch), lock_batch.service_available
