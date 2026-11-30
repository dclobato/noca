#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Broadcast a scoreboard refresh when committed rejudge history changes."""

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from animator.services.event_stream_service import AnimatorEventStream
from shared.services.contest_rejudge_board import load_rejudge_revisions

logger = logging.getLogger(__name__)


async def watch_scoreboard_rejudges(
    session_factory: async_sessionmaker[AsyncSession], stream: AnimatorEventStream, *, interval_seconds: float = 5
) -> None:
    """Poll revisions in one query across connected scoreboards and fan out refreshes."""
    revisions: dict[str, int] = {}
    while True:
        ids = stream.watched_contest_ids()
        try:
            if ids:
                async with session_factory() as session:
                    updated = await load_rejudge_revisions(session, ids, started_only=True)
                for contest_id, revision in updated.items():
                    if revision != revisions.get(contest_id):
                        stream.refresh_contest(contest_id)
                revisions = updated
            else:
                revisions.clear()
        except Exception:
            logger.exception("Could not check judging updates for Animator scoreboards")
        await asyncio.sleep(interval_seconds)
