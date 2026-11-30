#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Create, update, and remove contest users."""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from web.models.contest import Contest
from web.models.users import UberAdmin, User
from web.services.contest_service import ensure_chief_judge_reassignable, reconcile_chief_judge
from web.services.contest_service.locking import lock_contest_for_update

from .events import capture_user_state, record_user_added, record_user_updated
from .models import EMAIL_UNSET
from .permissions import ensure_contest_user_add_or_edit_allowed, ensure_contest_user_remove_allowed
from .sites import resolve_site_for_user
from .validation import ensure_role_allowed, normalize_optional_email, normalize_username, resolve_password


async def create_user(
    session: AsyncSession,
    contest: Contest,
    actor: User | UberAdmin,
    *,
    username: str,
    fullname: str,
    role: RoleEnum,
    password: str | None,
    email: str | None = None,
    site_id: str | None = None,
    location: str | None = None,
    allow_concurrent_login: bool = True,
) -> tuple[User, str]:
    """Create a contest user and persist it immediately.

    Args:
        allow_concurrent_login: Whether this user may hold several sessions from
            several places once the contest starts. The default matches the
            column's, so a caller that says nothing creates the user the way
            every user behaved before the single-session policy existed.

    A user added after the start is recorded as a staff ``USER_ADDED`` contest event in
    the same transaction (#391). The contest row is locked first, so the chief-judge
    change reconciliation may make is read from the row it writes.
    """
    ensure_contest_user_add_or_edit_allowed(contest)
    ensure_role_allowed(role)
    username = normalize_username(username)
    await lock_contest_for_update(session, contest)
    # Re-check on the locked row: the contest may have ended (or been ended now)
    # while this request waited for the lock.
    ensure_contest_user_add_or_edit_allowed(contest)
    chief_judge_before = contest.chief_judge_id

    actual_password = resolve_password(password)
    site = await resolve_site_for_user(session, contest, role=role, site_id=site_id)
    new_user = User(
        username=username,
        fullname=fullname,
        role=role,
        contest_id=contest.id,
        email_normalizado=None,
        site_id=site.id if site is not None else None,
        location=location or None,
        allow_concurrent_login=allow_concurrent_login,
    )
    new_user.site = site
    new_user.email_normalizado = normalize_optional_email(email)

    if isinstance(actor, UberAdmin):
        new_user.created_by_uberadmin_id = actor.id
    else:
        new_user.created_by_admin_id = actor.id

    new_user.password = actual_password

    session.add(new_user)
    try:
        await session.flush()
        if role is RoleEnum.JUDGE:
            await reconcile_chief_judge(session, contest)
        await record_user_added(session, contest, actor, new_user, chief_judge_before=chief_judge_before)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if "uq_users_contest_username" in str(exc):
            raise ValueError("A user with that username already exists in this contest.") from exc
        raise
    await session.refresh(new_user)

    return new_user, actual_password


async def update_user(
    session: AsyncSession,
    contest: Contest,
    user: User,
    *,
    actor: User | UberAdmin,
    fullname: str,
    role: RoleEnum | None,
    password: str | None = None,
    email: str | None | object = EMAIL_UNSET,
    site_id: str | None = None,
    location: str | None = None,
    allow_concurrent_login: bool | None = None,
    session_policy_for_teams_only: bool = False,
) -> str | None:
    """Update a contest user's profile fields and optional password.

    Args:
        allow_concurrent_login: The new session policy for this user, or
            ``None`` to leave it as it is. It is deliberately tri-state rather
            than a plain bool: the credentials-only path and every caller that
            does not render the control must be able to leave the flag alone
            rather than silently reset it to the default. Setting it to ``True``
            also releases the user's IP binding, matching the contest-wide lift
            -- an address kept past the rule that recorded it is a trap the next
            time the rule is applied.
        actor: Who edits the user, recorded on the contest event (#391).
        role: The new role, or ``None`` to keep the role of the locked row (the
            single-user edit form, which cannot change it, so a concurrent role
            change is never undone by a stale copy).
        session_policy_for_teams_only: Apply ``allow_concurrent_login`` only when
            the locked row is a team (the edit form, which renders the control for
            teams only).

    An edit that changes something while the contest runs is recorded as a staff
    ``USER_UPDATED`` contest event. The contest row is locked, then the user row is
    re-read under its own lock (always in that order), so the eligibility check, the
    diff and the chief-judge change come from the rows being written.
    """
    ensure_contest_user_add_or_edit_allowed(contest)
    if role is not None:
        ensure_role_allowed(role)
    await lock_contest_for_update(session, contest)
    ensure_contest_user_add_or_edit_allowed(contest)
    await session.refresh(user, with_for_update=True)
    role = role if role is not None else user.role
    if session_policy_for_teams_only and role is not RoleEnum.TEAM:
        allow_concurrent_login = None
    before = await capture_user_state(session, contest, user)
    if role is not RoleEnum.JUDGE:
        await ensure_chief_judge_reassignable(session, contest, user)
    site = await resolve_site_for_user(session, contest, role=role, site_id=site_id)

    user.fullname = fullname
    user.role = role
    if email is not EMAIL_UNSET:
        user.email_normalizado = normalize_optional_email(None if email is None else str(email))
    user.site_id = site.id if site is not None else None
    user.site = site
    user.location = location or None
    if allow_concurrent_login is not None:
        user.allow_concurrent_login = allow_concurrent_login
        if allow_concurrent_login:
            # Releasing one user follows the contest-wide lift: the rule is off
            # for them, so the address it recorded is gone rather than waiting
            # to be enforced again if the rule comes back. No epoch bump -- the
            # policy has stopped applying, so there is no session to supersede.
            user.locked_ip = None
            user.locked_at = None

    actual_password: str | None = None
    if password:
        actual_password = resolve_password(password)
        user.password = actual_password

    await session.flush()
    await reconcile_chief_judge(session, contest)
    await record_user_updated(session, contest, actor, user, before)
    await session.commit()
    return actual_password


async def update_user_credentials(
    session: AsyncSession,
    contest: Contest,
    user: User,
    *,
    email: str | None | object = EMAIL_UNSET,
    password: str | None = None,
) -> str | None:
    """Update only a contest user's email and optional password.

    Unlike :func:`update_user`, this is permitted even after the contest has
    finished so admins can still deliver or reset login credentials. It never
    touches the profile fields (name, role, site, location) that stay frozen
    once the contest is over.
    """
    if email is not EMAIL_UNSET:
        user.email_normalizado = normalize_optional_email(None if email is None else str(email))

    actual_password: str | None = None
    if password:
        actual_password = resolve_password(password)
        user.password = actual_password

    await session.flush()
    await session.commit()
    return actual_password


async def remove_user(
    session: AsyncSession,
    contest: Contest,
    user: User,
) -> None:
    """Remove a contest user and persist the deletion.

    The contest row is locked first, the order every user writer follows: deleting
    the current chief judge updates the contest through ``ON DELETE SET NULL``, so
    taking the user first could deadlock with a concurrent edit (#391).
    """
    ensure_contest_user_remove_allowed(contest)
    await lock_contest_for_update(session, contest)
    ensure_contest_user_remove_allowed(contest)
    await ensure_chief_judge_reassignable(session, contest, user)
    removed_user_id = user.id
    await session.delete(user)
    await session.flush()
    await reconcile_chief_judge(session, contest, excluded_user_id=removed_user_id)
    await session.commit()
