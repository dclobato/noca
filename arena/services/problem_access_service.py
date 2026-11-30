#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Central access policy for disabled and retired Arena problems."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services.arena_problem_set_service import problem_in_any_set_for_user
from shared.db_schema.arena import (
    arena_classes,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_submissions,
)
from shared.enumerations import ArenaRole


@dataclass(frozen=True, slots=True)
class ActorPrivileges:
    """An Arena user's privileges as the database holds them now.

    Attributes:
        role: The user's current role.
        can_edit: Whether the user may currently manage the problem base.
    """

    role: ArenaRole
    can_edit: bool

    @property
    def is_admin(self) -> bool:
        """Whether the user is currently an Arena administrator."""
        return self.role == ArenaRole.ARENA_ADMIN

    @property
    def may_edit_problems(self) -> bool:
        """Whether the user may currently add or edit Arena problems."""
        return self.is_admin or self.can_edit


async def current_actor_privileges(session: AsyncSession, user_id: str) -> ActorPrivileges | None:
    """Read a user's standing fresh from the database.

    The request authenticated its user before it began; a check repeated after
    waiting for a lock reads the account again, because an administrator can
    deactivate it, demote it or revoke ``can_edit`` meanwhile. The account must
    still clear the same gates every authenticated request clears
    (``evaluate_account_access_gates``: active, confirmed, age rules).

    Args:
        session: The request's session.
        user_id: The user to read.

    Returns:
        ActorPrivileges | None: The current privileges, or ``None`` when the
        account no longer exists or may no longer hold a session.
    """
    # Imported here: the auth service imports half of the Arena services.
    from arena.services.arena_auth_service import evaluate_account_access_gates

    user = await session.scalar(
        select(ArenaUser).where(ArenaUser.id == user_id).execution_options(populate_existing=True)
    )
    if user is None or evaluate_account_access_gates(user) is not None:
        return None
    return ActorPrivileges(role=ArenaRole(user.role), can_edit=bool(user.can_edit))


def accepts_free_practice(*, enabled: bool, retired_at: datetime | None) -> bool:
    """Report whether a problem still accepts submissions outside an assignment.

    Retirement and disablement both close free practice while leaving existing
    problem-set assignments usable.  The submission service enforces this rule
    and the problem detail page renders from it, so both read it from here
    rather than restating it.

    Args:
        enabled: The problem's ``enabled`` flag.
        retired_at: When the problem was retired, or ``None`` if it is not.

    Returns:
        bool: ``True`` when a submission with no problem set would be accepted.
    """
    return enabled and retired_at is None


async def can_view_problem(
    session: AsyncSession,
    problem: ArenaProblem,
    *,
    viewer_id: str,
    viewer_role: ArenaRole,
    viewer_can_edit: bool,
) -> bool:
    """Authorize public or historical access to one Arena problem."""
    if problem.enabled and problem.retired_at is None:
        return True
    if viewer_role == ArenaRole.ARENA_ADMIN:
        return True
    if viewer_can_edit and problem.owner_id == viewer_id:
        return True
    submitted = await session.scalar(
        select(arena_submissions.c.id)
        .where(arena_submissions.c.problem_id == problem.id, arena_submissions.c.user_id == viewer_id)
        .limit(1)
    )
    if submitted is not None:
        return True
    assigned = await session.scalar(
        select(arena_problem_sets.c.id)
        .select_from(
            arena_problem_set_problems.join(
                arena_problem_sets,
                arena_problem_set_problems.c.problem_set_id == arena_problem_sets.c.id,
            ).join(arena_classes, arena_problem_sets.c.class_id == arena_classes.c.id)
        )
        .where(
            arena_problem_set_problems.c.problem_id == problem.id,
            arena_classes.c.teacher_id == viewer_id,
        )
        .limit(1)
    )
    if assigned is not None:
        return True
    return await problem_in_any_set_for_user(session, problem_id=problem.id, user_id=viewer_id)
