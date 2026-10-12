#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Freeze per-verdict submission counts next to an Arena problem-set snapshot.

The class-wide report needs the *distribution* of a student's attempts, not only
the best verdict per problem. Counting that live would drift away from the frozen
AC column the moment a problem is purged or a submission is rejudged after the
deadline, so the counts are written while the rest of the set is being frozen and
read back from there afterwards.

Two consumers share this module:

  - ``snapshot_problem_set`` (``shared/services/arena_problem_set_snapshots.py``),
    which already reads every submission's active verdict to compute the best
    verdict per problem and writes the counts from that same read, so the frozen
    AC column and the frozen counts always describe the same instant.
  - the v24.0.0 backfill script, which rebuilds the counts of already frozen sets
    from the submissions that are still present and only keeps the result when it
    reproduces the frozen best verdict of every (student, problem).

Nothing here commits; the caller owns the transaction boundary.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_problem_set_verdict_count_snapshots,
    arena_problem_sets,
)
from shared.enumerations import VERDICT_PRIORITY

_VERDICT_RANK = {verdict.value: index for index, verdict in enumerate(VERDICT_PRIORITY)}


def count_judged_verdicts(verdicts: Iterable[str | None]) -> dict[str, int]:
    """Count judged submissions per verdict, dropping the still-pending ones.

    A submission whose active judgment has no ``final_verdict`` yet is not a
    result, so it belongs to neither a verdict column nor the denominator. The
    same rule the frozen ``best_verdict`` already uses.

    Args:
        verdicts: The active-judgment verdicts of one (user, problem) pair.

    Returns:
        dict: Verdict value to how many submissions ended in it, without
        ``None`` keys and without zero entries.
    """
    counts: Counter[str] = Counter(verdict for verdict in verdicts if verdict is not None)
    return dict(counts)


def best_verdict_from_counts(counts: Mapping[str, int]) -> str | None:
    """Return the strongest verdict present in a per-verdict count mapping.

    Counterpart of ``_best_verdict`` over frozen submissions: the backfill uses
    it to check that rebuilt counts still reproduce the frozen best verdict.

    Args:
        counts: Verdict value to submission count for one (user, problem) pair.

    Returns:
        The strongest verdict with a non-zero count, or ``None`` when nothing
        was judged.
    """
    known = [verdict for verdict, count in counts.items() if count > 0 and verdict in _VERDICT_RANK]
    return max(known, key=_VERDICT_RANK.__getitem__) if known else None


def verdict_count_rows(
    *,
    set_id: str,
    verdicts: Mapping[tuple[str, str], Sequence[str | None]],
    problem_ids: Iterable[str],
) -> list[dict[str, Any]]:
    """Build the frozen count rows for one problem set.

    Args:
        set_id: The problem set being frozen.
        verdicts: Active-judgment verdicts keyed by ``(user_id, problem_id)``.
        problem_ids: The problems that belong to the set, as the membership
            snapshot records them. A submission to a problem the set no longer
            contains is dropped rather than counted.

    Returns:
        list: One row per (user, problem, verdict) that occurred, ready for a
        multi-row insert. A problem nobody attempted contributes no row.
    """
    members = set(problem_ids)
    rows: list[dict[str, Any]] = []
    for (user_id, problem_id), submissions in sorted(verdicts.items()):
        if problem_id not in members:
            continue
        for verdict, count in sorted(count_judged_verdicts(submissions).items()):
            rows.append(
                {
                    "problem_set_id": set_id,
                    "user_id": user_id,
                    "snapshot_problem_key": problem_id,
                    "final_verdict": verdict,
                    "submission_count": count,
                }
            )
    return rows


async def write_verdict_counts(
    session: AsyncSession,
    *,
    set_id: str,
    verdicts: Mapping[tuple[str, str], Sequence[str | None]],
    problem_ids: Iterable[str],
    now: datetime,
) -> int:
    """Replace one set's frozen counts and stamp the set's counts marker.

    The delete makes the write idempotent, which the backfill relies on: a set
    whose counts are rebuilt twice ends up with one copy. Stamping
    ``arena_problem_sets.verdict_counts_frozen_at`` is what tells the class report
    that the set *has* frozen counts, as opposed to having none at all.

    Args:
        session: Active async session; the caller commits or rolls back.
        set_id: Problem set whose counts are written.
        verdicts: Active-judgment verdicts keyed by ``(user_id, problem_id)``.
        problem_ids: The problems the set's membership snapshot records.
        now: The freeze timestamp recorded on the set.

    Returns:
        int: The number of count rows written.
    """
    rows = verdict_count_rows(set_id=set_id, verdicts=verdicts, problem_ids=problem_ids)
    await session.execute(
        delete(arena_problem_set_verdict_count_snapshots).where(
            arena_problem_set_verdict_count_snapshots.c.problem_set_id == set_id
        )
    )
    if rows:
        await session.execute(arena_problem_set_verdict_count_snapshots.insert(), rows)
    await session.execute(
        update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(verdict_counts_frozen_at=now)
    )
    await session.flush()
    return len(rows)
