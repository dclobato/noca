#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The full-reconcile badge pass, applied in batches of users (#322).

A full pass derives the complete desired ledger, which on a large platform is far
too much to hold, load or write at once. It is therefore split by user, all in
the caller's transaction and under the cycle-state lock:

1. The population badges -- the ones that rank or join a population larger than
   any user -- are derived once, in SQL, into the pass table
   (``arena_badge_population``).
2. Users are paged by id, :data:`USER_BATCH` at a time, keyset-ordered. A page
   holds the users with at least one submission or one badge, so a holder whose
   history is gone is still visited, and revoked.
3. For each page, one streamed read of its users' history feeds the per-user
   families (``arena_badge_user_pass``); with its users' rows of the pass table
   they form the complete desired state *for those users*, which
   ``apply_badge_awards`` applies with ``scope_user_ids`` set to the page. Each
   user is in exactly one page, so each gets one call and at most one
   notification per pass.

Every per-user family reads only the evaluated user's own history, so the split
cannot change a result; the population rules see everyone because they ran before
any page. Every list a statement binds is bounded by a module constant rather
than by the population. The incremental pass does not come here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_user_badges as _badges
from shared.db_schema.arena import arena_users as _users
from shared.services.arena_badge_data import AcEvent, NonAcEvent, load_pair_history
from shared.services.arena_badge_population import build_pass_population, drop_pass_population, read_pass_population
from shared.services.arena_badge_rules import award_streaks, upsert_streaks
from shared.services.arena_badge_rules_catalogue import award_languages
from shared.services.arena_badge_rules_effort import award_effort_badges
from shared.services.arena_badge_rules_per_ac import per_ac_awards
from shared.services.arena_badge_rules_sequences import award_this_is_the_way, lococoder_awards
from shared.services.arena_badge_user_pass import page_badges
from shared.services.arena_badge_writer import BadgeAwards, BadgeWriteCounts, apply_badge_awards

__all__ = ["USER_BATCH", "FullPassResult", "per_user_badges", "reconcile_full_pass"]

# Users evaluated and written together. Each statement of a page binds at most
# this many user ids (or a chunk of them), whatever the size of the platform.
USER_BATCH = 1000


@dataclass(frozen=True)
class FullPassResult:
    """What a full pass wrote, and the newest judgment it saw.

    Attributes:
        counts: Inserted, re-anchored and revoked rows, summed over the pages.
        last_finished_at: The latest ``finished_at`` among the pass's AC and
            non-AC events, or ``None`` when it saw none.
    """

    counts: BadgeWriteCounts
    last_finished_at: datetime | None


async def per_user_badges(
    session: AsyncSession,
    events: list[AcEvent],
    non_ac_events: list[NonAcEvent],
    *,
    with_population: bool,
) -> BadgeAwards:
    """Derive the badges of the families that read only each user's own history.

    The incremental pass uses this over its watermark batch, with
    ``with_population`` so the effort family also derives EXPLORER, FULL_HOUSE,
    LONE_WOLF and FLAWLESS. The full pass feeds the same rules from one streamed
    read per page instead (:func:`page_badges`).

    Returns:
        The families' awards; they own disjoint badges, so they merge cleanly.
    """
    desired: BadgeAwards = {}
    if events:
        desired |= per_ac_awards(events, await load_pair_history(session, events))
        desired |= await award_streaks(session, events)
        desired |= await award_effort_badges(session, events, with_population=with_population)
        desired |= await award_languages(session, events)
        desired |= await award_this_is_the_way(session, events)
    desired |= lococoder_awards(non_ac_events)
    return desired


async def _user_pages(session: AsyncSession) -> AsyncIterator[list[str]]:
    """Yield the ids of the users with a submission or a badge, :data:`USER_BATCH` at a time."""
    active = or_(
        exists().where(_submissions.c.user_id == _users.c.id),
        exists().where(_badges.c.user_id == _users.c.id),
    )
    last: str | None = None
    while True:
        statement = select(_users.c.id).where(active).order_by(_users.c.id).limit(USER_BATCH)
        if last is not None:
            statement = statement.where(_users.c.id > last)
        page = list((await session.execute(statement)).scalars())
        if not page:
            return
        yield page
        last = page[-1]


async def reconcile_full_pass(session: AsyncSession, *, now: datetime) -> FullPassResult:
    """Derive and apply the complete badge ledger, one page of users at a time.

    Args:
        session: Active async session; the caller owns the transaction and holds
            the cycle-state lock.
        now: The pass's current time.

    Returns:
        The summed write counts and the newest event ``finished_at`` seen.
    """
    inserted = reanchored = revoked = 0
    last_finished_at: datetime | None = None
    await build_pass_population(session, now=now)
    async for page in _user_pages(session):
        own = await page_badges(session, page, staged_members=True)  # staged by build_pass_population
        await upsert_streaks(session, own.streak_rows)
        desired = await read_pass_population(session, page) | own.awards
        counts = await apply_badge_awards(session, desired, full_reconcile=True, scope_user_ids=page)
        inserted, reanchored, revoked = (
            inserted + counts.inserted,
            reanchored + counts.reanchored,
            revoked + counts.revoked,
        )
        seen = [at for at in (own.last_finished_at, last_finished_at) if at is not None]
        last_finished_at = max(seen, default=None)
    await drop_pass_population(session)
    return FullPassResult(BadgeWriteCounts(inserted, reanchored, revoked), last_finished_at)
