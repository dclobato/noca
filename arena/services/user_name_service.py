#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation and every write of an Arena account's name.

``arena_users.nome`` is the effective name. A user with a linked Google account
may choose Google as its source; that choice is materialized in ``nome`` rather
than resolved on read, so searches, orderings, reports and the minor shield keep
reading one column. The identity row carries what the choice needs: the last
valid claim (``google_name``), the choice (``use_google_name``) and the typed
name to return to (``manual_name``).

Invariants, also enforced by a CHECK constraint: with the choice off
``manual_name`` is null; with it on ``manual_name`` is set and ``nome`` equals
the last synchronized ``google_name``.

Every transition follows one protocol in the caller's transaction: validate the
input, lock the account, re-read name and identity under the lock, then decide.
A decision taken from an object loaded before the lock could overwrite a change
that committed in between. Callers finish any external call before entering,
because the lock is held until their transaction ends. The caller commits.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from shared.services.arena_account_lifecycle import lock_arena_user

logger = logging.getLogger(__name__)

MAX_NAME_LENGTH = 120
FALLBACK_NAME = "Arena user"


class InvalidNameError(ValueError):
    """A typed name is blank or longer than the column allows."""

    def __init__(self) -> None:
        super().__init__(f"Name is required (max {MAX_NAME_LENGTH} characters).")


class NameSourceUnavailableError(ValueError):
    """Google cannot be selected as the name source for this account.

    Attributes:
        reason: ``"not_linked"`` when the account has no Google identity, or
            ``"no_google_name"`` when no valid name claim has been stored.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def normalize_name(value: object) -> str | None:
    """Return a storable name, or None when the value is not one.

    The same rule serves typed names and Google's claim. A value is never
    truncated: a name cut short is a different name.

    Args:
        value: Candidate name of any type.

    Returns:
        str | None: The stripped name, or None when the value is not a string,
            is blank, or exceeds ``MAX_NAME_LENGTH`` after stripping.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > MAX_NAME_LENGTH:
        return None
    return stripped


def signup_name(claim: object, email: str | None) -> str:
    """Pick the name a Google-first account is created with.

    Args:
        claim: Google's optional ``name`` claim.
        email: Google's verified address, used when the claim is unusable.

    Returns:
        str: The valid claim, else the address's local part cut to the column
            limit, else ``FALLBACK_NAME``. Never blank, never over the limit.
    """
    name = normalize_name(claim)
    if name is not None:
        return name
    local_part = (email or "").split("@", 1)[0].strip()[:MAX_NAME_LENGTH].strip()
    return local_part or FALLBACK_NAME


async def _lock_and_reload(
    session: AsyncSession, user_id: str
) -> tuple[ArenaUser, ArenaUserGoogleIdentity | None] | None:
    """Lock an account and re-read its name and Google identity under the lock.

    Pending changes are flushed first so the re-read cannot discard them. Only
    ``nome`` is refreshed on the user: refreshing the whole entity would reset
    relationships a caller still reads afterwards.

    Args:
        session: Active async database session.
        user_id: Account whose name state is about to change.

    Returns:
        tuple[ArenaUser, ArenaUserGoogleIdentity | None] | None: The account and
            its identity as currently committed, or None when the account no
            longer exists.
    """
    await session.flush()
    if await lock_arena_user(session, user_id) is None:
        return None
    user = await session.get(ArenaUser, user_id)
    if user is None:
        return None
    await session.refresh(user, attribute_names=["nome"])
    identity = (
        await session.execute(
            select(ArenaUserGoogleIdentity)
            .where(ArenaUserGoogleIdentity.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return user, identity


def _restore_manual_name(user: ArenaUser, identity: ArenaUserGoogleIdentity) -> None:
    """Return to the kept manual name and clear the Google choice."""
    if identity.manual_name:
        user.nome = identity.manual_name
    identity.manual_name = None
    identity.use_google_name = False


async def record_google_name_claim(session: AsyncSession, *, user_id: str, identity_id: str, claim: object) -> bool:
    """Store the name claim of a verified Google login and follow it if chosen.

    An unusable claim changes nothing: the last valid name stays available and
    an active choice resumes on the next login that carries a valid claim.

    Args:
        session: Active async database session.
        user_id: Account the Google identity belongs to.
        identity_id: The identity whose Google account made the claim. A login
            resolves it before the lock; if it was unlinked or replaced by
            another Google account since, the claim belongs to nobody here.
        claim: Google's optional ``name`` claim.

    Returns:
        bool: True when the account's effective name changed.
    """
    name = normalize_name(claim)
    if name is None:
        return False
    user, identity = await _lock_and_reload(session, user_id) or (None, None)
    if user is None or identity is None or identity.id != identity_id:
        return False
    identity.google_name = name
    changed = identity.use_google_name and user.nome != name
    if changed:
        user.nome = name
        logger.info("Synchronized the name of Arena user %s from Google", user_id)
    await session.flush()
    return changed


async def select_name_source(session: AsyncSession, *, user_id: str, use_google: bool) -> bool:
    """Choose Google or the typed name as the source of the account's name.

    Selecting the source already in effect is a no-op, so selecting Google twice
    never replaces the kept manual name with the Google one.

    Args:
        session: Active async database session.
        user_id: Account making the choice.
        use_google: True for Google, false for the typed name.

    Returns:
        bool: True when the source changed.

    Raises:
        NameSourceUnavailableError: If the account has no Google identity, or
            Google is selected before a valid name claim was stored.
    """
    user, identity = await _lock_and_reload(session, user_id) or (None, None)
    if user is None or identity is None:
        raise NameSourceUnavailableError("not_linked")
    if identity.use_google_name == use_google:
        return False
    if use_google:
        if identity.google_name is None:
            raise NameSourceUnavailableError("no_google_name")
        identity.manual_name = user.nome
        user.nome = identity.google_name
        identity.use_google_name = True
    else:
        _restore_manual_name(user, identity)
    await session.flush()
    logger.info("Arena user %s selected %s as name source", user_id, "Google" if use_google else "Arena")
    return True


async def set_manual_name(
    session: AsyncSession,
    *,
    user_id: str,
    name: str,
    keep_source_if_unchanged: bool = False,
) -> str:
    """Write a typed name, ending any Google synchronization.

    The kept manual name is dropped, not restored: the text just typed is the
    manual name now, and a later switch or unlink must not bring an older one back.

    Args:
        session: Active async database session.
        user_id: Account being renamed.
        name: The typed name; stripped before validation.
        keep_source_if_unchanged: When true, a name equal to the current one
            leaves the source alone. The profile form submits the name with
            every save, so an unchanged value is not an edit.

    Returns:
        str: The normalized name now in effect.

    Raises:
        InvalidNameError: If the name is blank or too long. Nothing is written.
    """
    normalized = normalize_name(name)
    if normalized is None:
        raise InvalidNameError
    state = await _lock_and_reload(session, user_id)
    if state is None:
        return normalized
    user, identity = state
    if keep_source_if_unchanged and user.nome == normalized:
        return normalized
    user.nome = normalized
    if identity is not None and identity.use_google_name:
        identity.use_google_name = False
        identity.manual_name = None
    await session.flush()
    return normalized


async def restore_manual_name_for_unlink(session: AsyncSession, *, user_id: str) -> None:
    """Return an account to its typed name before its Google identity is removed.

    Args:
        session: Active async database session.
        user_id: Account whose identity is about to be deleted.
    """
    user, identity = await _lock_and_reload(session, user_id) or (None, None)
    if user is None or identity is None:
        return
    if identity.use_google_name:
        _restore_manual_name(user, identity)
        await session.flush()
