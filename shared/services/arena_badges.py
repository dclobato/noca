#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Award Arena gamification badges from Accepted submissions.

Owned by the rating worker's badge-assignment loop. :func:`compute_badge_awards`
evaluates the relevant submissions, asks every rule family which badges are
currently earned, and hands the result to ``arena_badge_writer`` as a desired
state.

Every badge names the submission that earned it. ``submission_id`` is
``NOT NULL``, so a rule that cannot derive an anchor awards nothing rather than
awarding a claim with nothing behind it, and deleting a submission deletes the
badges that named it.

Two passes share the rule implementations:

* The **full-reconcile** pass evaluates all history, so its result is the whole
  desired ledger. It runs in batches of users (``arena_badge_reconcile``, #322).
  Rows it does not name are revoked -- a badge whose criterion stopped holding,
  or whose anchoring submission was rejudged off Accepted, goes away -- and rows
  whose canonical submission moved are re-anchored in place, keeping
  ``awarded_at`` while eligibility is uninterrupted.
* The **incremental** pass is a performance optimization bounded by a watermark.
  It sees a subset of history, so it may only insert; revoking from a partial
  view would delete every badge it did not look at.

Because the full pass owns correctness, it visits every user with a submission
or a badge even when they have no event: an empty desired state for a user is
exactly the situation in which their last remaining badges must be revoked.

Data access lives in ``arena_badge_data``, the writes in ``arena_badge_writer``,
the per-submission rules in ``arena_badge_rules_per_ac``, the aggregate rules
(streaks, FULL_CLEAR) in ``arena_badge_rules``, and ROCK_CRACKER in
``arena_badge_rules_rock_cracker``. On a full pass the population badges -- FIRST_SOLVER,
FIRST_TO_HAND_IN, ALMOST_LATE, CLEAN_CODE, ROCK_CRACKER, LONE_WOLF, FLAWLESS,
FULL_CLEAR, EXPLORER and FULL_HOUSE -- are derived in SQL by ``arena_badge_population``
instead (#322); the incremental pass keeps the Python rules, and CLEAN_CODE, which
ranks a whole solver population, runs on the full pass only. See
``docs/ARENA_BADGES.md``, ``docs/SHARED_SERVICES.md`` and
``docs/ARCHITECTURE_RATING.md`` for the model.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.arena_badge_data import (
    AcEvent,
    NonAcEvent,
    as_utc,
    fetch_ac_events,
    fetch_recent_non_ac_submissions,
)
from shared.services.arena_badge_pass_state import (
    finish_full_pass,
    finish_incremental,
    is_full_pass_due,
    load_state_for_update,
    lock_cycle_transaction,
)
from shared.services.arena_badge_reconcile import per_user_badges, reconcile_full_pass
from shared.services.arena_badge_rules import award_full_clear
from shared.services.arena_badge_rules_catalogue import award_first_solver
from shared.services.arena_badge_rules_per_ac import PerAcAccumulator, per_ac_awards
from shared.services.arena_badge_rules_rock_cracker import reconcile_rock_cracker
from shared.services.arena_badge_rules_sets import award_almost_late, award_first_to_hand_in
from shared.services.arena_badge_writer import BadgeAwards, apply_badge_awards

__all__ = ["BADGE_RULES_VERSION", "PerAcAccumulator", "compute_badge_awards", "per_ac_awards"]

_LOGGER = logging.getLogger(__name__)

#: Compatibility version of everything a pending full pass depends on (#323).
#: A paged pass resumes only when this is unchanged, so bump it by hand -- code
#: review enforces it, nothing else -- whenever any of these change: a derivation
#: rule, threshold, time zone or anchor selection; the population SQL; the
#: schema or contents of a staged table; or the order of pages or the cursor.
BADGE_RULES_VERSION = 1


async def compute_badge_awards(
    session: AsyncSession,
    *,
    full_reconcile: bool | None = None,
    reconcile_interval_seconds: int = 86400,
    lookback_seconds: int = 600,
    now: datetime | None = None,
) -> int:
    """Evaluate submissions and reconcile the badge ledger in one transaction. Caller commits.

    The cycle lock is held for the caller's transaction, so this waits for any
    other badge cycle, including one committing pages. A full pass here is
    complete when the caller commits, so it supersedes any pending paged pass.
    An incremental pass leaves the watermark alone while such a pass is pending.

    Args:
        session: Active async session.
        full_reconcile: Force the mode. When ``None``, the mode is derived from
            the persisted ``last_reconciled_at``, so a cycle that merely came
            round on the timer does not reconcile more often than
            ``reconcile_interval_seconds``. The loop passes ``True`` for its
            startup cycle when the worker was asked to compute on startup.
        reconcile_interval_seconds: Minimum age of the last reconciliation before
            the next automatic full reconcile (only used when ``full_reconcile`` is
            ``None``).
        lookback_seconds: Overlap applied to the incremental watermark.
        now: Optional injected current time (for deterministic tests).

    Returns:
        Number of badge rows newly inserted this cycle.
    """
    now = now or datetime.now(UTC)
    await lock_cycle_transaction(session)
    state = await load_state_for_update(session, now)
    watermark = as_utc(state.last_processed_at) if state is not None and state.last_processed_at is not None else None

    if full_reconcile is None:
        full_reconcile = is_full_pass_due(state, now, reconcile_interval_seconds)

    if full_reconcile:
        counts = (await reconcile_full_pass(session, now=now)).counts
        await finish_full_pass(session, state, now)
    else:
        events = await fetch_ac_events(session, False, watermark, lookback_seconds)
        non_ac_events = await fetch_recent_non_ac_submissions(session, False, watermark, lookback_seconds)
        desired = await _incremental_badges(session, events, non_ac_events, now=now)
        counts = await apply_badge_awards(session, desired, full_reconcile=False)
        newest = max([e.finished_at for e in events] + [e.finished_at for e in non_ac_events], default=None)
        await finish_incremental(session, state, now, newest)
    _LOGGER.info(
        "Badge %s pass: %d awarded, %d re-anchored, %d revoked, %d users notified",
        "full-reconcile" if full_reconcile else "incremental",
        counts.inserted,
        counts.reanchored,
        counts.revoked,
        counts.notified,
    )
    return counts.inserted


async def _incremental_badges(
    session: AsyncSession,
    events: list[AcEvent],
    non_ac_events: list[NonAcEvent],
    *,
    now: datetime,
) -> BadgeAwards:
    """Ask every rule family which badges the incremental batch currently earns.

    The batch is a subset of history, so the result may only be inserted. The
    population rules run in Python over the touched users and problems; the full
    pass derives them in SQL instead (``arena_badge_reconcile``). CLEAN_CODE
    ranks a whole solver population and so runs on the full pass only.

    The families own disjoint badges, so their results merge without collision.
    """
    desired = await per_user_badges(session, events, non_ac_events, with_population=True)
    if events:
        desired |= await award_full_clear(session, events)
        desired |= await award_first_solver(session, events)
        desired |= await award_first_to_hand_in(session, events)
        desired |= await award_almost_late(session, events, now=now, full_reconcile=False)
    affected_problem_ids = {event.problem_id for event in events}
    affected_problem_ids.update(event.problem_id for event in non_ac_events)
    desired |= await reconcile_rock_cracker(session, full_reconcile=False, affected_problem_ids=affected_problem_ids)
    return desired
