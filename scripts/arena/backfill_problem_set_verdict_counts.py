#!/usr/bin/env python3
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rebuild the frozen per-verdict submission counts of sets closed before v24.0.0.

v24.0.0 starts writing ``arena_problem_set_verdict_count_snapshots`` when a
problem set is frozen, next to the best verdict per problem it already froze. Sets
that were frozen earlier have no such rows, so the class-wide report shows no
attempt distribution for them -- not an approximation reconstructed on the fly,
which could disagree with the frozen AC column the same row displays.

This script rebuilds those rows from the submissions that are still present. A set
is only written when its rebuild is faithful:

  - no snapshotted problem of the set was purged, since a purge deletes the
    problem's submissions and with them the attempts the snapshot still reports;
  - for every (student, problem) the frozen results cover, the best verdict
    derived from the rebuilt counts equals the frozen ``best_verdict``;
  - no rebuilt (student, problem) exists outside the frozen results, which would
    mean the submissions describe a later instant than the freeze.

A set that fails any of these keeps its NULL marker and is reported with the
reason. It stays without data rather than gaining numbers that contradict the
frozen AC column beside them. Rerunning is safe: the write replaces whatever the
previous run left, and a set that already has a marker is never re-selected.

Usage:
    uv run python scripts/arena/backfill_problem_set_verdict_counts.py [--dry-run]
        [--set-id UUID]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from arena.config import settings as arena_settings
from arena.database import create_engine, create_session_factory
from arena.services.arena_problem_set_service import set_tied_verdicts_for_sets
from shared.app_logging import configure_logging
from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_problem_set_result_snapshots,
    arena_problem_sets,
)
from shared.services.arena_account_lifecycle import lock_arena_derived_data
from shared.services.arena_problem_set_verdict_counts import (
    best_verdict_from_counts,
    count_judged_verdicts,
    verdict_count_rows,
    write_verdict_counts,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SetOutcome:
    """What the backfill did with one problem set.

    Attributes:
        set_id: Problem set examined.
        set_name: Its display name, for the report an operator reads.
        rows: Verdict-count rows written; zero when the set was skipped.
        reason: Why the set was skipped; empty when it was rebuilt.
    """

    set_id: str
    set_name: str
    rows: int = 0
    reason: str = ""

    @property
    def rebuilt(self) -> bool:
        """Whether the set's counts were written."""
        return not self.reason


@dataclass(frozen=True)
class BackfillSummary:
    """Every set the backfill looked at, and what became of it."""

    outcomes: tuple[SetOutcome, ...]
    dry_run: bool

    @property
    def rebuilt(self) -> tuple[SetOutcome, ...]:
        """Sets whose counts were rebuilt."""
        return tuple(outcome for outcome in self.outcomes if outcome.rebuilt)

    @property
    def skipped(self) -> tuple[SetOutcome, ...]:
        """Sets left without data, each with its reason."""
        return tuple(outcome for outcome in self.outcomes if not outcome.rebuilt)


async def _candidate_sets(session: AsyncSession, *, set_id: str | None) -> list[tuple[str, str]]:
    """Return the frozen sets that still have no verdict counts.

    Args:
        session: Active async database session.
        set_id: Restrict the pass to one problem set, or ``None`` for all.

    Returns:
        list: ``(set_id, set_name)`` per set with membership history and a NULL
        counts marker, ordered by name.
    """
    has_history = (
        select(arena_problem_set_membership_snapshots.c.problem_set_id)
        .where(arena_problem_set_membership_snapshots.c.problem_set_id == arena_problem_sets.c.id)
        .exists()
    )
    statement = (
        select(arena_problem_sets.c.id, arena_problem_sets.c.name)
        .where(
            has_history,
            arena_problem_sets.c.membership_frozen_at.is_not(None),
            arena_problem_sets.c.verdict_counts_frozen_at.is_(None),
        )
        .order_by(arena_problem_sets.c.name)
        .with_for_update()
    )
    if set_id is not None:
        statement = statement.where(arena_problem_sets.c.id == set_id)
    return [(row.id, row.name) for row in await session.execute(statement)]


async def _membership(session: AsyncSession, set_id: str) -> tuple[list[str], list[str]]:
    """Return a set's frozen membership keys and the purged ones among them.

    Args:
        session: Active async database session.
        set_id: Problem set to read.

    Returns:
        tuple: Every frozen problem key, and the subset whose live problem was
        purged (their submissions were deleted with it).
    """
    rows = (
        await session.execute(
            select(
                arena_problem_set_membership_snapshots.c.snapshot_problem_key,
                arena_problem_set_membership_snapshots.c.problem_id,
            ).where(arena_problem_set_membership_snapshots.c.problem_set_id == set_id)
        )
    ).all()
    keys = [row.snapshot_problem_key for row in rows]
    purged = [row.snapshot_problem_key for row in rows if row.problem_id is None]
    return keys, purged


async def _frozen_best_verdicts(session: AsyncSession, set_id: str) -> dict[tuple[str, str], str | None]:
    """Return the frozen best verdict of every (student, problem) of a set.

    Args:
        session: Active async database session.
        set_id: Problem set to read.

    Returns:
        dict: ``(user_id, snapshot_problem_key)`` to the best verdict frozen at
        closure, ``None`` where nothing had been judged yet.
    """
    rows = await session.execute(
        select(
            arena_problem_set_result_snapshots.c.user_id,
            arena_problem_set_result_snapshots.c.snapshot_problem_key,
            arena_problem_set_result_snapshots.c.best_verdict,
        ).where(arena_problem_set_result_snapshots.c.problem_set_id == set_id)
    )
    return {(row.user_id, row.snapshot_problem_key): row.best_verdict for row in rows}


def _unfaithful_reason(
    *,
    keys: list[str],
    purged: list[str],
    verdicts: dict[tuple[str, str], list[str | None]],
    frozen: dict[tuple[str, str], str | None],
) -> str:
    """Explain why a rebuilt set cannot stand in for its frozen results.

    Args:
        keys: The set's frozen membership problem keys.
        purged: The subset of those whose live problem was purged.
        verdicts: The active-judgment verdicts still present, keyed by
            ``(user_id, problem_id)``.
        frozen: The frozen best verdict per ``(user_id, snapshot_problem_key)``.

    Returns:
        str: The reason to skip the set, or an empty string when the rebuild
        reproduces the frozen results exactly.
    """
    if purged:
        return f"snapshotted problem(s) {', '.join(sorted(purged))} were purged, so their attempts are gone"
    members = set(keys)
    for (user_id, problem_key), frozen_best in sorted(frozen.items()):
        rebuilt = best_verdict_from_counts(count_judged_verdicts(verdicts.get((user_id, problem_key), [])))
        if rebuilt != frozen_best:
            return (
                f"rebuilt best verdict {rebuilt or 'none'} disagrees with the frozen "
                f"{frozen_best or 'none'} for user {user_id} on problem {problem_key}"
            )
    uncovered = sorted(
        (user_id, problem_id)
        for user_id, problem_id in verdicts
        if problem_id in members and (user_id, problem_id) not in frozen
    )
    if uncovered:
        user_id, problem_id = uncovered[0]
        return (
            f"submissions of user {user_id} on problem {problem_id} are not covered by the frozen "
            "results, so they postdate the closure"
        )
    return ""


async def backfill_verdict_counts(
    session: AsyncSession,
    *,
    dry_run: bool = False,
    set_id: str | None = None,
    now: datetime | None = None,
) -> BackfillSummary:
    """Rebuild the frozen verdict counts of the sets that lack them.

    Args:
        session: Active async database session; commits unless ``dry_run``.
        dry_run: Report what would change without writing anything.
        set_id: Restrict the pass to one problem set, or ``None`` for all.
        now: Freeze timestamp recorded on the sets that are rebuilt; defaults to
            the current time.

    Returns:
        BackfillSummary: One outcome per candidate set, so a skipped set is never
        silent.
    """
    frozen_at = now or datetime.now(UTC)
    outcomes: list[SetOutcome] = []
    # Serialize with snapshot, reopen, purge, and account deletion before reading
    # candidates. Their shared lock must precede the candidate query's row locks.
    await lock_arena_derived_data(session)
    for candidate_id, candidate_name in await _candidate_sets(session, set_id=set_id):
        keys, purged = await _membership(session, candidate_id)
        frozen = await _frozen_best_verdicts(session, candidate_id)
        verdicts = {
            (user_id, problem_id): pair_verdicts
            for (_set_id, user_id, problem_id), pair_verdicts in (
                await set_tied_verdicts_for_sets(session, [candidate_id])
            ).items()
        }
        reason = _unfaithful_reason(keys=keys, purged=purged, verdicts=verdicts, frozen=frozen)
        if reason:
            logger.info("skip set %s (%s): %s", candidate_id, candidate_name, reason)
            outcomes.append(SetOutcome(set_id=candidate_id, set_name=candidate_name, reason=reason))
            continue
        if dry_run:
            rows = len(verdict_count_rows(set_id=candidate_id, verdicts=verdicts, problem_ids=keys))
            logger.info("would rebuild set %s (%s): %d count row(s)", candidate_id, candidate_name, rows)
            outcomes.append(SetOutcome(set_id=candidate_id, set_name=candidate_name, rows=rows))
            continue
        rows = await write_verdict_counts(
            session,
            set_id=candidate_id,
            verdicts=verdicts,
            problem_ids=keys,
            now=frozen_at,
        )
        logger.info("rebuilt set %s (%s): %d count row(s)", candidate_id, candidate_name, rows)
        outcomes.append(SetOutcome(set_id=candidate_id, set_name=candidate_name, rows=rows))
    if not dry_run:
        await session.commit()
    return BackfillSummary(outcomes=tuple(outcomes), dry_run=dry_run)


def _parse_args() -> argparse.Namespace:
    """Parse the command-line arguments.

    Returns:
        argparse.Namespace: Parsed options.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    parser.add_argument("--set-id", default=None, help="restrict the pass to one problem set")
    return parser.parse_args()


async def _main() -> int:
    """Run one backfill pass.

    Returns:
        int: Process exit status.
    """
    args = _parse_args()
    engine = create_engine(arena_settings.db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            summary = await backfill_verdict_counts(session, dry_run=args.dry_run, set_id=args.set_id)
    finally:
        await engine.dispose()

    mode = "DRY RUN" if summary.dry_run else "SUCCESS"
    for outcome in summary.skipped:
        print(f"SKIPPED {outcome.set_name} ({outcome.set_id}): {outcome.reason}")
    print(
        f"{mode}: {len(summary.rebuilt)} set(s) rebuilt, {len(summary.skipped)} skipped, "
        f"{sum(outcome.rows for outcome in summary.outcomes)} count row(s) in total"
    )
    return 0


if __name__ == "__main__":
    configure_logging(logging_level=logging.INFO)
    raise SystemExit(asyncio.run(_main()))
