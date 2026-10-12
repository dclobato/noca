#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Database side of the Google identity linked to an Arena account.

Every lookup keys on ``google_sub``, never on the email: a Google account's
address can change while its subject identifier cannot, so matching on email
would let a re-used or re-assigned address land on the wrong Arena account.

The caller owns the transaction, per the Arena service convention. These
functions flush where a later step in the same request needs the row to exist,
but they never commit.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from arena.services import user_name_service
from arena.services.google_oauth_service import GoogleIdentityClaims
from shared.services.arena_account_lifecycle import lock_arena_user
from shared.services.imageprocessing_service.models import ImageProcessingResult

logger = logging.getLogger(__name__)
_MAX_PICTURE_URL_LENGTH = 2048


async def get_identity_by_sub(session: AsyncSession, google_sub: str) -> ArenaUserGoogleIdentity | None:
    """Load the Google identity for a subject claim, if one is linked.

    Args:
        session: Active async database session.
        google_sub: Google's stable subject identifier.

    Returns:
        ArenaUserGoogleIdentity | None: The linked identity, or None when this
            Google account is unknown to Arena.
    """
    result = await session.execute(
        select(ArenaUserGoogleIdentity).where(ArenaUserGoogleIdentity.google_sub == google_sub)
    )
    return result.scalar_one_or_none()


async def get_identity_for_user(session: AsyncSession, user_id: str) -> ArenaUserGoogleIdentity | None:
    """Load the Google identity linked to an Arena account, if any.

    Args:
        session: Active async database session.
        user_id: Arena user id.

    Returns:
        ArenaUserGoogleIdentity | None: The linked identity, or None.
    """
    result = await session.execute(select(ArenaUserGoogleIdentity).where(ArenaUserGoogleIdentity.user_id == user_id))
    return result.scalar_one_or_none()


async def link_identity(
    session: AsyncSession,
    *,
    user_id: str,
    claims: GoogleIdentityClaims,
) -> ArenaUserGoogleIdentity:
    """Attach a Google identity to an Arena account.

    Does not pre-check availability. Uniqueness is guaranteed by the two UNIQUE
    constraints on the table, never by a lookup-then-insert, which is a TOCTOU:
    two simultaneous link attempts would both see the row as free. The caller
    handles the resulting IntegrityError as a stated conflict.

    A valid name claim is stored, but the account keeps its current name: using
    Google's is an explicit choice made later from the profile.

    Args:
        session: Active async database session.
        user_id: Arena account to attach the identity to.
        claims: Verified Google claims.

    Returns:
        ArenaUserGoogleIdentity: The newly created, flushed identity row.
    """
    identity = ArenaUserGoogleIdentity(
        user_id=user_id,
        google_sub=claims.sub,
        google_email=claims.email,
        google_email_verified=claims.email_verified,
        google_picture_url=normalized_picture_url(claims.picture),
        google_name=user_name_service.normalize_name(claims.name),
        linked_at=datetime.now(UTC),
    )
    session.add(identity)
    await session.flush()
    logger.info("Linked a Google identity to Arena user %s", user_id)
    return identity


async def unlink_identity(session: AsyncSession, identity: ArenaUserGoogleIdentity) -> None:
    """Detach a Google identity from its Arena account.

    An account whose name follows Google returns to its kept manual name first,
    in the same transaction, so every unlink path -- the user's, an
    administrator's, and the pending-signup transfer -- restores it.

    Args:
        session: Active async database session.
        identity: The identity row to remove.
    """
    user_id = identity.user_id
    await user_name_service.restore_manual_name_for_unlink(session, user_id=user_id)
    await session.delete(identity)
    await session.flush()
    logger.info("Unlinked the Google identity of Arena user %s", user_id)


async def touch_last_login(session: AsyncSession, identity: ArenaUserGoogleIdentity) -> None:
    """Record that this Google identity was just used to log in.

    Args:
        session: Active async database session.
        identity: The identity that authenticated.
    """
    identity.last_login_at = datetime.now(UTC)
    await session.flush()


async def update_picture_claim(
    session: AsyncSession,
    identity: ArenaUserGoogleIdentity,
    picture_url: str | None,
) -> None:
    """Persist the latest optional picture claim from a verified Google login.

    Args:
        session: Active async database session.
        identity: Linked Google identity being refreshed.
        picture_url: Optional OpenID Connect picture URL.
    """
    identity.google_picture_url = normalized_picture_url(picture_url)
    await session.flush()


async def lock_linked_identity(session: AsyncSession, identity: ArenaUserGoogleIdentity) -> bool:
    """Lock the owning account and confirm this identity is still the one linked to it.

    Every writer that touches both rows takes the account lock first and the
    identity row second; writing the identity first lets two transactions each
    hold one and wait for the other (PostgreSQL ``40P01``). A request that
    resolved its identity before the lock must also find out whether that
    identity was unlinked, or replaced by another Google account, in between.
    Call this after any external call and before the first identity write.

    Args:
        session: Active async database session with no pending identity change.
        identity: The identity this request resolved before taking the lock.

    Returns:
        bool: True when the account still exists and still holds this identity,
            which is then refreshed in place. False means nothing may be written.
    """
    identity_id, user_id = identity.id, identity.user_id
    if await lock_arena_user(session, user_id) is None:
        return False
    current_id = await session.scalar(
        select(ArenaUserGoogleIdentity.id).where(ArenaUserGoogleIdentity.user_id == user_id)
    )
    if current_id != identity_id:
        return False
    await session.refresh(identity)
    return True


def normalized_picture_url(picture_url: str | None) -> str | None:
    """Return a picture claim that fits persistent storage, or no claim."""
    if picture_url and len(picture_url) <= _MAX_PICTURE_URL_LENGTH:
        return picture_url
    return None


async def store_google_avatar(
    session: AsyncSession,
    *,
    identity: ArenaUserGoogleIdentity,
    user: ArenaUser,
    processed: ImageProcessingResult,
) -> bool:
    """Replace the local Google avatar cache with an already downloaded picture.

    The download is the caller's, made before :func:`lock_linked_identity`, so
    no call leaves the process while the account lock is held. The effective
    avatar revision changes only when Google is the selected source and the
    bytes differ.

    Args:
        session: Active async database session holding the account lock.
        identity: Linked Google identity, as confirmed under the lock.
        user: Owning Arena user whose visible avatar may change.
        processed: Validated, resized picture from ``GoogleAvatarService.download``.

    Returns:
        bool: True when the cached avatar bytes or MIME type changed.
    """
    changed = (
        identity.google_avatar_base64 != processed.avatar_base64 or identity.google_avatar_mime != processed.mime_type
    )
    identity.google_avatar_base64 = processed.avatar_base64
    identity.google_avatar_mime = processed.mime_type
    identity.google_avatar_refreshed_at = datetime.now(UTC)
    if changed and identity.use_google_avatar:
        user.bump_avatar_revision()
    await session.flush()
    return changed


async def set_google_avatar_selected(
    session: AsyncSession,
    *,
    identity: ArenaUserGoogleIdentity,
    user: ArenaUser,
    selected: bool,
) -> bool:
    """Select Google or Arena as the canonical avatar source.

    Args:
        session: Active async database session.
        identity: User's linked Google identity.
        user: Owning Arena user.
        selected: True for Google, false for the Arena upload or fallback.

    Returns:
        bool: True when the visible source changed.

    Raises:
        ValueError: If Google is selected before a valid cache exists.
    """
    if selected and identity.cached_avatar is None:
        raise ValueError("Google profile picture has not been downloaded.")
    if identity.use_google_avatar == selected:
        return False
    identity.use_google_avatar = selected
    user.bump_avatar_revision()
    await session.flush()
    return True
