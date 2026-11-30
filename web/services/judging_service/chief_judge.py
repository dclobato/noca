#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Chief judge management helpers."""

from __future__ import annotations

from typing import NamedTuple

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.enumerations import RoleEnum
from web.models import Contest, Problem, Submission, User, VerdictOverride
from web.models.users import UberAdmin
from web.services.contest_service import list_contest_judge_ids, validate_chief_judge_assignment
from web.services.contest_service.locking import lock_contest_for_update
from web.services.contest_user_service.events import record_chief_judge_changed


class ChiefJudgeAdminPanel(NamedTuple):
    """Chief-judge panel data for the admin UI."""

    current_chief_judge: User | None
    judges: list[User]
    can_remove: bool


async def list_contest_judges(session: AsyncSession, contest: Contest) -> list[User]:
    """Return all judges in the contest."""
    result = await session.execute(
        select(User)
        .where(User.contest_id == contest.id, User.role == RoleEnum.JUDGE)
        .order_by(User.fullname, User.username)
        .options(selectinload(User.site))
    )
    return list(result.scalars().all())


async def _ensure_contest_has_no_judges(session: AsyncSession, contest: Contest) -> None:
    """Ensure the chief judge may be cleared: a contest with judges must keep one."""
    if await list_contest_judge_ids(session, contest):
        raise HTTPException(
            status_code=400,
            detail=(
                "A contest with judges must have a chief judge. "
                "Hand the role over to another judge instead of clearing it."
            ),
        )


async def get_chief_judge_admin_panel(session: AsyncSession, contest: Contest) -> ChiefJudgeAdminPanel:
    """Build the chief-judge admin panel model."""
    judges = await list_contest_judges(session, contest)
    current_chief_judge = next((judge for judge in judges if judge.id == contest.chief_judge_id), None)
    if current_chief_judge is None and contest.chief_judge_id is not None:
        current_chief_judge = (
            await session.execute(
                select(User)
                .where(User.id == contest.chief_judge_id, User.contest_id == contest.id)
                .options(selectinload(User.site))
            )
        ).scalar_one_or_none()

    can_remove = False
    if current_chief_judge is not None and not judges:
        has_override = (
            await session.execute(
                select(VerdictOverride.id)
                .join(Submission, VerdictOverride.submission_id == Submission.id)
                .join(Problem, Submission.problem_id == Problem.id)
                .where(
                    VerdictOverride.overridden_by == current_chief_judge.id,
                    Problem.contest_id == contest.id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        can_remove = has_override is None

    return ChiefJudgeAdminPanel(
        current_chief_judge=current_chief_judge,
        judges=judges,
        can_remove=can_remove,
    )


async def set_chief_judge(
    session: AsyncSession,
    contest: Contest,
    judge_id: str | None,
    requesting_user: UberAdmin | User,
) -> Contest:
    """Assign or clear the contest chief judge.

    The contest row is locked before the current chief judge is read, the same order
    the user writers use, and a real change after the start is recorded as a staff
    ``CHIEF_JUDGE_CHANGED`` contest event (#391).
    """
    if not isinstance(requesting_user, UberAdmin) and requesting_user.id != contest.owner_user_id:
        raise HTTPException(status_code=403)
    await lock_contest_for_update(session, contest)
    before = contest.chief_judge_id
    if judge_id is None or not judge_id.strip():
        await _ensure_contest_has_no_judges(session, contest)
        contest.chief_judge_id = None
        await session.flush()
        await record_chief_judge_changed(session, contest, requesting_user, before=before)
        return contest

    errors = await validate_chief_judge_assignment(session, contest, judge_id)
    if errors:
        raise HTTPException(status_code=400, detail=errors[0])

    contest.chief_judge_id = judge_id
    await session.flush()
    await record_chief_judge_changed(session, contest, requesting_user, before=before)
    return contest


async def remove_chief_judge(
    session: AsyncSession,
    contest: Contest,
    requesting_user: UberAdmin | User,
) -> Contest:
    """Clear the contest chief judge if removal is allowed."""
    from .errors import ChiefJudgeRemovalBlockedError

    if not isinstance(requesting_user, UberAdmin) and requesting_user.id != contest.owner_user_id:
        raise HTTPException(status_code=403)
    await lock_contest_for_update(session, contest)
    if contest.chief_judge_id is None:
        await session.flush()
        return contest
    before = contest.chief_judge_id

    has_override = (
        await session.execute(
            select(VerdictOverride.id)
            .join(Submission, VerdictOverride.submission_id == Submission.id)
            .join(Problem, Submission.problem_id == Problem.id)
            .where(
                VerdictOverride.overridden_by == contest.chief_judge_id,
                Problem.contest_id == contest.id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if has_override is not None:
        raise ChiefJudgeRemovalBlockedError

    await _ensure_contest_has_no_judges(session, contest)

    contest.chief_judge_id = None
    await session.flush()
    await record_chief_judge_changed(session, contest, requesting_user, before=before)
    return contest
