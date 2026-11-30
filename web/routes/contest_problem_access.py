#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Who may read a contest's problems, and from when.

Shared by the problem pages and the public sample downloads, so both apply the
same pre-start gate. The locked downloads also re-decide contest access once
they hold the problem lock (:func:`contest_access_recheck`): a contest
deactivated while a request waited must not still serve it.
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from shared.services.locked_testcase_reads import (
    Recheck,
    TestCaseNotPublic,
    TestCaseReadUnavailable,
    lock_testcase_publication,
    read_unavailable_error,
)
from web.config import settings
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import UberAdmin, User


def _prestart_role_blocked(role: RoleEnum, contest: Contest) -> bool:
    """Return whether ``role`` must wait for the contest start to read problems.

    Raises:
        HTTPException: ``403`` for a role that never reads contest problems.
    """
    if role in (RoleEnum.UBERADMIN, RoleEnum.ADMIN):
        return False
    if role == RoleEnum.JUDGE:
        return False
    if role in (RoleEnum.TEAM, RoleEnum.STAFF):
        return not (contest.is_running or contest.is_past)
    raise HTTPException(status_code=403)


def _prestart_access_blocked(actor: UberAdmin | User, contest: Contest) -> bool:
    """Return whether ``actor`` must wait for the contest start to read problems.

    Raises:
        HTTPException: ``403`` for a role that never reads contest problems.
    """
    return _prestart_role_blocked(actor.role, contest)


def _check_role_access(role: RoleEnum, contest: Contest) -> None:
    """Refuse a role that may not read this contest's problems now.

    Raises:
        HTTPException: ``403`` for a role without access, or before the start for
            a team or staff member.
    """
    if role in (RoleEnum.UBERADMIN, RoleEnum.ADMIN, RoleEnum.JUDGE, RoleEnum.TEAM, RoleEnum.STAFF):
        if _prestart_role_blocked(role, contest):
            raise HTTPException(status_code=403)
        return
    raise HTTPException(status_code=403)


def _check_access(actor: UberAdmin | User, contest: Contest) -> None:
    """Refuse an actor who may not read this contest's problems now.

    Raises:
        HTTPException: ``403`` for a role without access, or before the start for
            a team or staff member.
    """
    _check_role_access(actor.role, contest)


async def refresh_contest_state(session: AsyncSession, contest: Contest) -> None:
    """Reload the contest fields its access rules read, from the row as it is now."""
    await session.refresh(contest, attribute_names=["active", "start_time", "duration_minutes", "chief_judge_id"])


async def current_contest_role(session: AsyncSession, contest: Contest, actor: UberAdmin | User) -> RoleEnum | None:
    """Read the actor's role in ``contest`` fresh from the database.

    The request resolved its actor before it began; a check repeated after
    waiting for a lock reads it again, because a roster import or an
    administrator can demote or remove a contest user, or disable an
    UberAdmin, meanwhile.

    Args:
        session: The request's session.
        contest: The contest the actor must still belong to.
        actor: The request's actor.

    Returns:
        RoleEnum | None: The current role, or ``None`` when the account is gone,
        disabled, or no longer belongs to the contest.
    """
    if isinstance(actor, UberAdmin):
        found = await session.scalar(
            select(UberAdmin.id).where(UberAdmin.id == actor.id, UberAdmin.is_enabled.is_(True))
        )
        return RoleEnum.UBERADMIN if found is not None else None
    role = await session.scalar(select(User.role).where(User.id == actor.id, User.contest_id == contest.id))
    return None if role is None else RoleEnum(role)


def contest_access_recheck(
    session: AsyncSession,
    contest: Contest,
    actor: UberAdmin | User,
    *,
    require_admin: bool = False,
    require_judging_editor: bool = False,
) -> Recheck:
    """Return the under-lock check that the actor may still read the contest.

    It refreshes the contest and reads the actor's role again. A contest
    deactivated meanwhile, or an actor no longer in it, answers like an unknown
    one (``404``). The problem pages' role and pre-start rules are applied to the
    current role; with ``require_admin`` the role must also still administer the
    contest (``403`` otherwise), as the administrators' reference download needs.

    Args:
        session: The request's session.
        contest: The request's contest, refreshed in place.
        actor: The request's actor.
        require_admin: Whether the actor must still be a contest administrator.

    Returns:
        Recheck: An async callable that raises to refuse.
    """
    contest_id = contest.id

    async def _recheck() -> None:
        await refresh_contest_state(session, contest)
        role = await current_contest_role(session, contest, actor) if contest.active else None
        if role is None:
            raise TestCaseNotPublic(contest_id)
        if require_admin and role not in (RoleEnum.UBERADMIN, RoleEnum.ADMIN):
            raise HTTPException(status_code=403)
        if (
            require_judging_editor
            and role not in (RoleEnum.UBERADMIN, RoleEnum.ADMIN)
            and (role != RoleEnum.JUDGE or actor.id != contest.chief_judge_id or contest.upcoming)
        ):
            raise HTTPException(status_code=403)
        _check_role_access(role, contest)

    return _recheck


async def lock_web_problem_data(
    session: AsyncSession, contest: Contest, problem_id: str, *, recheck: Recheck | None = None
) -> None:
    """Hold a contest-scoped publication lock while consuming its test data."""
    scoped_id = await session.scalar(
        select(Problem.id).where(Problem.id == problem_id, Problem.contest_id == contest.id)
    )
    if scoped_id is None:
        raise HTTPException(404)
    try:
        await lock_testcase_publication(session, "contest", problem_id, settings.PROBLEM_TESTCASE_DIR)
        if recheck is not None:
            await recheck()
    except TestCaseNotPublic as exc:
        raise HTTPException(404) from exc
    except TestCaseReadUnavailable as exc:
        raise read_unavailable_error() from exc
