#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Row lock on a contest, taken before a contest-level change is decided (#391).

Contest-level actions (start/end now, scoreboard and problem-set release, metadata,
chief-judge and user changes) re-read the contest ``FOR UPDATE`` before their guards,
so the state they diff and the "nothing changed" decision come from the row they are
about to write, and two concurrent requests run one after the other. The lock order
is always the contest row first, then any user row.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from shared.db_datetime import as_utc
from web.models.contest import Contest


async def lock_contest_for_update(session: AsyncSession, contest: Contest) -> Contest:
    """Lock the contest row and refresh the loaded instance from it.

    Call it before mutating the contest in this transaction: the refresh overwrites
    the instance's attributes with the committed values.

    Args:
        session: The request session.
        contest: The contest already loaded for the request.

    Returns:
        The same instance, refreshed under the lock.
    """
    # FOR NO KEY UPDATE, not FOR UPDATE: it serializes every caller of this helper
    # (and still blocks a delete of the row), but it does not conflict with the
    # FOR KEY SHARE that inserting a site, user or contest event takes on the contest
    # through its foreign key. With FOR UPDATE, two batch imports that each created a
    # site and then locked the contest would deadlock.
    locked = await session.scalar(
        select(Contest)
        .where(Contest.id == contest.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked is None:
        return contest
    # SQLite reads the UTC start back naive; relabel it (shared.db_datetime) without marking it dirty,
    # so callers comparing it with an aware clock behave as they do on PostgreSQL.
    set_committed_value(locked, "start_time", as_utc(locked.start_time))
    return locked
