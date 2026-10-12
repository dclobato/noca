#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The single queue of notices a user must acknowledge, from two separate sources.

The mandatory pop-up shows one notice at a time out of two sources that share
nothing but this module:

- platform announcements (``shared.services.announcement_acknowledgment_service``),
  with their own eligibility -- published after the account's latest activation
  -- and their own ledger, ``arena_announcement_acknowledgments``;
- compulsory class notices (``arena_class_board_acknowledgment_service``),
  owed through the user's own recipient rows.

Each source answers for itself, with its own query, its oldest pending notice
and how many it has pending. Nothing is merged in SQL, so neither source's
rules can leak into the other: the activation cutoff is not applied to class
notices and the retroactivity of class notices is not applied to platform
announcements. This module only decides which of the two heads comes first and
adds the two counts.

**Order of the queue.** Publication instant ascending, then origin, then id.
The origin order is fixed: a platform announcement comes before a class notice
published at the very same instant. Ids are compared only inside one source,
which each source does itself. The order holds only for this queue; the notice
board lists newest first.

Nothing here writes, and there is deliberately no cache in front of it: the
class half is a question about the user's own rows, which a process-wide "no
required notice exists" answer cannot short-circuit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from arena.services.arena_class_board_acknowledgment_service import oldest_pending_class_notice
from shared.services.announcement_acknowledgment_service import pending_required_announcement


class NoticeOrigin(StrEnum):
    """Where a notice of the mandatory queue comes from."""

    GLOBAL = "global"
    CLASS = "class"


#: Position of each origin when two notices share a publication instant.
_ORIGIN_ORDER = {NoticeOrigin.GLOBAL: 0, NoticeOrigin.CLASS: 1}


@dataclass(frozen=True, slots=True)
class PendingRequiredNotice:
    """The notice a user must acknowledge next, whatever its source.

    ``class_id`` and ``class_name`` are set only for ``NoticeOrigin.CLASS``.
    ``pending_total`` counts both sources.
    """

    origin: NoticeOrigin
    id: str
    title: str
    body: str
    published_by_label: str
    published_at: datetime
    pending_total: int
    class_id: str | None = None
    class_name: str | None = None


async def next_pending_required_notice(session: AsyncSession, *, user_id: str) -> PendingRequiredNotice | None:
    """Return the first notice of the user's mandatory queue, with the size of the queue.

    Args:
        session: Active database session.
        user_id: The Arena user's id.

    Returns:
        PendingRequiredNotice | None: The notice to show, or ``None`` when
        neither source has anything pending for the user.
    """
    platform = await pending_required_announcement(session, user_id=user_id)
    of_class = await oldest_pending_class_notice(session, user_id=user_id)
    total = (platform.pending_total if platform else 0) + (of_class.pending_total if of_class else 0)

    heads: list[PendingRequiredNotice] = []
    if platform is not None:
        heads.append(
            PendingRequiredNotice(
                origin=NoticeOrigin.GLOBAL,
                id=platform.announcement.id,
                title=platform.announcement.title,
                body=platform.announcement.body,
                published_by_label=platform.announcement.published_by_label,
                published_at=platform.announcement.published_at,
                pending_total=total,
            )
        )
    if of_class is not None:
        heads.append(
            PendingRequiredNotice(
                origin=NoticeOrigin.CLASS,
                id=of_class.announcement.id,
                title=of_class.announcement.title,
                body=of_class.announcement.body,
                published_by_label=of_class.announcement.published_by_label,
                published_at=of_class.announcement.published_at,
                pending_total=total,
                class_id=of_class.announcement.class_id,
                class_name=of_class.class_name,
            )
        )
    if not heads:
        return None
    return min(heads, key=lambda notice: (notice.published_at, _ORIGIN_ORDER[notice.origin]))
