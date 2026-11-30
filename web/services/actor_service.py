#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import RoleEnum
from web.models import Contest, UberAdmin, User
from web.services.htmx_redirect_service import build_auth_redirect_exception
from web.services.session_guard import enforce_session_policy, load_request_contest_user
from web.services.session_service import (
    build_session_auth_redirect_exception,
    get_validated_auth_token,
    mark_auth_refresh_eligible,
)


async def load_enabled_uberadmin(
    request: Request,
    session: AsyncSession,
    username: str | None,
) -> UberAdmin | None:
    """Load an enabled UberAdmin once for the request's database session.

    Args:
        request: Incoming request that caches the authenticated account.
        session: Database session that owns the returned account.
        username: Subject of the validated token.

    Returns:
        The enabled account, or None if the subject is absent or ineligible.
    """
    if username is None:
        return None
    cached: tuple[AsyncSession, UberAdmin] | None = getattr(request.state, "enabled_uberadmin", None)
    if cached is not None and cached[0] is session and cached[1].username == username:
        return cached[1]

    uberadmin = await session.scalar(
        select(UberAdmin).where(UberAdmin.username == username, UberAdmin.is_enabled.is_(True))
    )
    if uberadmin is not None:
        request.state.enabled_uberadmin = (session, uberadmin)
    return uberadmin


async def get_actor_from_token(
    request: Request,
    contest: Contest,
    session: AsyncSession,
) -> UberAdmin | User:
    """Resolve the authenticated actor for a contest-scoped route.

    Args:
        request: Incoming FastAPI request used to read the auth cookie and app auth service.
        contest: Contest the route is scoped to. Contest users must belong to this contest.
        session: Database session used to load the authenticated actor.

    Returns:
        The authenticated actor as either an `UberAdmin` or a contest `User`.

    Raises:
        HTTPException: With status code `302` redirecting to `/contests` when the auth cookie
            is missing, invalid, refers to another contest, or the actor is ineligible.

    Notes:
        Enabled UberAdmins can access any contest route using this dependency. Contest users are
        only accepted when the token `contest_id` matches the provided contest.
    """
    from shared.enumerations import ALL_CONTEST_ROLES

    result = get_validated_auth_token(request)
    if result is None:
        raise await build_session_auth_redirect_exception(request, session, "/contests")

    if result.aud == RoleEnum.UBERADMIN.value:
        uberadmin = await load_enabled_uberadmin(request, session, result.sub)
        if uberadmin:
            mark_auth_refresh_eligible(request)
            return uberadmin
    elif result.aud in [role.value for role in ALL_CONTEST_ROLES]:
        if (result.extra_data or {}).get("contest_id") != contest.id:
            raise build_auth_redirect_exception(request, "/contests")
        user = await load_request_contest_user(request, session, username=result.sub, contest_id=contest.id)
        if user:
            # Defensive: the global dependency has already applied the policy to
            # this request, and the verdict is cached, so this costs nothing --
            # but a route reached some other way is still governed.
            await enforce_session_policy(request, session)
            mark_auth_refresh_eligible(request)
            return user

    raise await build_session_auth_redirect_exception(request, session, "/contests")
