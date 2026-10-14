#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Presentation data about the people named in a similarity report.

The report itself carries identifiers and display names. A page that shows
avatars also needs each user's avatar revision, so the browser cache is busted
when a picture changes. This is a separate read on purpose: the JSON contract
does not expose it.

Functions take an explicit ``AsyncSession`` and never write.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_users


async def load_avatar_revisions(session: AsyncSession, user_ids: Iterable[str]) -> dict[str, int]:
    """Read the avatar revision of the given users.

    Args:
        session: Active database session.
        user_ids: Users named by the page being rendered.

    Returns:
        The revision by user id; a user that no longer exists is absent.
    """
    wanted = set(user_ids)
    if not wanted:
        return {}
    rows = await session.execute(
        select(arena_users.c.id, arena_users.c.avatar_revision).where(arena_users.c.id.in_(wanted))
    )
    return {user_id: int(revision or 0) for user_id, revision in rows}
