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
   notification per pass. Before the first write, every anchor the page will
   publish is locked (:func:`protect_anchors`), so a page whose staged rows name
   a deleted submission raises :class:`StaleBadgePage` instead of publishing an
   incomplete user. :func:`reconcile_page` is that page body, shared with the
   pass that commits pages (#323).

Every per-user family reads only the evaluated user's own history, so the split
cannot change a result; the population rules see everyone because they ran before
any page. Every list a statement binds is bounded by a module constant rather
than by the population. The incremental pass does not come here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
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
from shared.services.arena_badge_writer import BadgeAwards, BadgeWriteCounts, add_counts, apply_badge_awards

__all__ = [
    "ANCHOR_LOCK_CHUNK",
    "USER_BATCH",
    "FullPassResult",
    "PageResult",
    "StaleBadgePage",
    "next_user_page",
    "per_user_badges",
    "protect_anchors",
    "reconcile_full_pass",
    "reconcile_page",
]

# Users evaluated and written together. Each statement of a page binds at most
# this many user ids (or a chunk of them), whatever the size of the platform.
USER_BATCH = 1000

# Anchor submissions locked per statement by :func:`protect_anchors`.
ANCHOR_LOCK_CHUNK = 5000


class StaleBadgePage(Exception):
    """A page's desired badges name an anchor submission that is gone.

    Raised before the page writes anything. The staged population the page
    read is older than the database, so publishing it could leave a user
    without a badge another submission still earns. A paged pass restages and
    redoes the page; a single-transaction pass fails, and its caller rolls back.
    """


@dataclass(frozen=True)
class PageResult:
    """What one page wrote, and the newest judgment its history read saw.

    Attributes:
        counts: Rows inserted, re-anchored and revoked, and users notified.
        last_finished_at: The newest event ``finished_at`` of the page, or ``None``.
    """

    counts: BadgeWriteCounts
    last_finished_at: datetime | None


@dataclass(frozen=True)
class FullPassResult:
    """What a full pass wrote, and the newest judgment it saw.

    Attributes:
        counts: Inserted, re-anchored and revoked rows and notified users, summed over the pages.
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


async def next_user_page(session: AsyncSession, after: str | None) -> list[str]:
    """Return the next :data:`USER_BATCH` users with a submission or a badge, by id after ``after``.

    The keyset cursor of a full pass: a pass that commits pages stores the last id
    of each committed page and resumes from it.
    """
    active = or_(
        exists().where(_submissions.c.user_id == _users.c.id),
        exists().where(_badges.c.user_id == _users.c.id),
    )
    statement = select(_users.c.id).where(active).order_by(_users.c.id).limit(USER_BATCH)
    if after is not None:
        statement = statement.where(_users.c.id > after)
    return list((await session.execute(statement)).scalars())


async def _user_pages(session: AsyncSession) -> AsyncIterator[list[str]]:
    """Yield every page of :func:`next_user_page`, in order."""
    last: str | None = None
    while page := await next_user_page(session, last):
        yield page
        last = page[-1]


async def protect_anchors(session: AsyncSession, submission_ids: Collection[str]) -> None:
    """Lock every anchor submission a page will publish, through the page's commit.

    ``FOR KEY SHARE`` conflicts with the lock a ``DELETE`` takes, so no anchor can
    be deleted until the page commits -- including the anchor of a badge the page
    leaves unchanged, which no write would otherwise touch. Ids are locked in
    ascending order, :data:`ANCHOR_LOCK_CHUNK` at a time. On SQLite the clause
    renders as nothing and only the existence check remains.

    Under ``REPEATABLE READ``, a row deleted before the transaction's snapshot is
    simply absent; one deleted after it makes the lock raise a serialization
    failure, which a paged pass retries.

    Raises:
        StaleBadgePage: When any anchor no longer exists.
    """
    ordered = sorted(set(submission_ids))
    locked: set[str] = set()
    for start in range(0, len(ordered), ANCHOR_LOCK_CHUNK):
        statement = (
            select(_submissions.c.id)
            .where(_submissions.c.id.in_(ordered[start : start + ANCHOR_LOCK_CHUNK]))
            .order_by(_submissions.c.id)
            .with_for_update(read=True, key_share=True)
        )
        locked.update((await session.execute(statement)).scalars())
    if len(locked) != len(ordered):
        raise StaleBadgePage(f"{len(ordered) - len(locked)} anchor submission(s) are gone")


async def reconcile_page(session: AsyncSession, page: list[str]) -> PageResult:
    """Derive and apply the complete desired state of one page of users.

    The full pass's page body, shared by the single-transaction and paged passes.
    The population rows come from the staged pass table; the per-user families
    from one streamed read of the page's history. Every anchor is locked before
    the first write, so a page either publishes each of its users completely or
    raises before writing anything.

    Args:
        session: Active async session holding the staged pass tables.
        page: The page's user ids.

    Returns:
        The page's write counts and newest event ``finished_at``.

    Raises:
        StaleBadgePage: When a desired badge's anchor is gone.
    """
    own = await page_badges(session, page, staged_members=True)  # staged by build_pass_population
    desired = await read_pass_population(session, page) | own.awards
    await protect_anchors(session, desired.values())
    await upsert_streaks(session, own.streak_rows)
    counts = await apply_badge_awards(session, desired, full_reconcile=True, scope_user_ids=page)
    return PageResult(counts, own.last_finished_at)


async def reconcile_full_pass(session: AsyncSession, *, now: datetime) -> FullPassResult:
    """Derive and apply the complete badge ledger, one page of users at a time.

    Args:
        session: Active async session; the caller owns the transaction and holds
            the cycle-state lock.
        now: The pass's current time.

    Returns:
        The summed write counts and the newest event ``finished_at`` seen.

    Raises:
        StaleBadgePage: When an anchor was deleted after staging; the caller's
            rollback then undoes the whole pass.
    """
    total = BadgeWriteCounts()
    last_finished_at: datetime | None = None
    await build_pass_population(session, now=now)
    async for page in _user_pages(session):
        result = await reconcile_page(session, page)
        total = add_counts(total, result.counts)
        seen = [at for at in (result.last_finished_at, last_finished_at) if at is not None]
        last_finished_at = max(seen, default=None)
    await drop_pass_population(session)
    return FullPassResult(total, last_finished_at)
