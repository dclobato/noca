#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest events of user and chief-judge changes after the start (#391).

User events are staff-only and always name the affected user (``subject``), so a
password-only edit still says whose account changed. Credentials are recorded as the
fact of a change, never as a value, and IP-lock fields never at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind
from shared.enumerations import RoleEnum
from web.models import Contest, ContestEvent, Site, UberAdmin, User
from web.services.contest_event_service import actor_label, record_contest_event

#: Profile fields recorded with their old and new values.
_PROFILE_FIELDS = ("fullname", "role", "site", "location", "allow_concurrent_login")


@dataclass(frozen=True, slots=True)
class UserState:
    """What a user edit may change, captured under the row locks."""

    fullname: str
    role: str
    site: str | None
    location: str | None
    allow_concurrent_login: bool
    email: str | None
    password_hash: str
    chief_judge_id: str | None


async def _site_name(session: AsyncSession, site_id: str | None) -> str | None:
    if site_id is None:
        return None
    name = await session.scalar(select(Site.sitename).where(Site.id == site_id))
    return str(name) if name is not None else None


async def user_label_by_id(session: AsyncSession, user_id: str | None) -> str | None:
    """Return the ``Full Name (username)`` label of a contest user, or ``None``.

    Args:
        session: Database session.
        user_id: The user, or ``None``.

    Returns:
        The label, or ``None`` when there is no such user.
    """
    if user_id is None:
        return None
    user = await session.get(User, user_id)
    return actor_label(user) if user is not None else None


async def capture_user_state(session: AsyncSession, contest: Contest, user: User) -> UserState:
    """Snapshot the editable state of ``user`` and the contest's chief judge.

    Args:
        session: Database session.
        contest: The contest, locked.
        user: The user, refreshed under its lock.

    Returns:
        The snapshot.
    """
    return UserState(
        fullname=user.fullname,
        role=str(user.role.value if isinstance(user.role, RoleEnum) else user.role),
        site=await _site_name(session, user.site_id),
        location=user.location,
        allow_concurrent_login=bool(user.allow_concurrent_login),
        email=user.email_normalizado,
        password_hash=user.password_hash,
        chief_judge_id=contest.chief_judge_id,
    )


async def _subject(session: AsyncSession, user: User) -> dict[str, Any]:
    return {
        "username": user.username,
        "fullname": user.fullname,
        "role": str(user.role.value if isinstance(user.role, RoleEnum) else user.role),
        "site": await _site_name(session, user.site_id),
    }


async def _chief_judge_change(session: AsyncSession, before: str | None, after: str | None) -> dict[str, Any] | None:
    if before == after:
        return None
    return {"old": await user_label_by_id(session, before), "new": await user_label_by_id(session, after)}


async def record_user_added(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    user: User,
    *,
    chief_judge_before: str | None,
) -> ContestEvent | None:
    """Record ``USER_ADDED`` for a user created after the start.

    Args:
        session: The request session.
        contest: The contest.
        actor: Who created the user.
        user: The new, flushed user.
        chief_judge_before: The chief judge before chief-judge reconciliation.

    Returns:
        The event, or ``None`` before the start.
    """
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.USER_ADDED,
        actor=actor,
        staff={
            "subject": await _subject(session, user),
            "chief_judge": await _chief_judge_change(session, chief_judge_before, contest.chief_judge_id),
        },
        team_id=user.id if user.role is RoleEnum.TEAM else None,
    )


async def record_user_updated(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    user: User,
    before: UserState,
) -> ContestEvent | None:
    """Record ``USER_UPDATED`` when the edit actually changed something.

    Args:
        session: The request session.
        contest: The contest.
        actor: Who edited the user.
        user: The edited, flushed user.
        before: :func:`capture_user_state` taken before the edit.

    Returns:
        The event, or ``None`` when nothing changed or the contest has not started.
    """
    after = await capture_user_state(session, contest, user)
    changes = {
        field: {"old": getattr(before, field), "new": getattr(after, field)}
        for field in _PROFILE_FIELDS
        if getattr(before, field) != getattr(after, field)
    }
    credentials = [
        name
        for name, changed in (
            ("email", before.email != after.email),
            ("password", before.password_hash != after.password_hash),
        )
        if changed
    ]
    chief_judge = await _chief_judge_change(session, before.chief_judge_id, after.chief_judge_id)
    if not changes and not credentials and chief_judge is None:
        return None
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.USER_UPDATED,
        actor=actor,
        staff={
            "subject": await _subject(session, user),
            "changes": changes,
            "credentials_changed": credentials,
            "chief_judge": chief_judge,
        },
        team_id=user.id if user.role is RoleEnum.TEAM else None,
    )


async def record_chief_judge_changed(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    *,
    before: str | None,
) -> ContestEvent | None:
    """Record ``CHIEF_JUDGE_CHANGED`` when an explicit assignment changed the chief judge.

    Args:
        session: The request session.
        contest: The contest, holding the new chief judge.
        actor: Who assigned or cleared it.
        before: The chief judge before the change.

    Returns:
        The event, or ``None`` when unchanged or before the start.
    """
    change = await _chief_judge_change(session, before, contest.chief_judge_id)
    if change is None:
        return None
    return await record_contest_event(session, contest, ContestEventKind.CHIEF_JUDGE_CHANGED, actor=actor, staff=change)
