#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Durable rejudge data layered over the scoped scoreboard cache."""

from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from animator.models.query_records import ContestRecord
from animator.models.responses import ScoreboardSnapshotResponse
from animator.models.reveal_session import MedalCutoffs
from animator.services.feed_cache import AnimatorFeedCache
from shared.services.contest_rejudge_board import load_rejudge_revisions, load_rejudge_updates, load_rejudging_labels


class SnapshotRevisionChangedError(RuntimeError):
    """A snapshot could not settle on one committed rejudge revision."""


async def snapshot_with_rejudges(
    session: AsyncSession,
    contest: ContestRecord,
    *,
    site_id: str | None,
    cutoffs: MedalCutoffs | None,
    now: datetime,
    cache: AnimatorFeedCache | None,
    build: Callable[[], Awaitable[ScoreboardSnapshotResponse]],
) -> tuple[ScoreboardSnapshotResponse, int]:
    """Key a started snapshot by the database log, including when no SSE was open."""
    if not contest.has_started_at(now):
        if cache is None:
            return await build(), 0
        return await cache.snapshot(contest, site_id=site_id, cutoffs=cutoffs, now=now, build=build)

    async def revision() -> int:
        return (await load_rejudge_revisions(session, [contest.id])).get(contest.id, 0)

    # Validate the watermark around the full multi-query build or cache hit.
    # The watermark changes with both queue and settlement transactions.
    for _attempt in range(3):
        before = await revision()

        async def enriched(judging_revision: int = before) -> ScoreboardSnapshotResponse:
            response = await build()
            response.judging_revision = judging_revision
            if judging_revision:
                response.judging_updates = await load_rejudge_updates(session, contest.id, hide_completed_starts=True)
                response.rejudging_labels = sorted(await load_rejudging_labels(session, contest.id))
            return response

        if cache is None:
            response, age = await enriched(), 0
        else:
            response, age = await cache.snapshot(
                contest, site_id=site_id, cutoffs=cutoffs, now=now, judging_revision=before, build=enriched
            )
        if before == await revision():
            return response, age

    raise SnapshotRevisionChangedError("Judging updates changed while the scoreboard was loading.")
