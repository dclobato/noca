#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Persist a limit change on a started contest and record it in the contest event log (#391).

Both limit paths that a running contest permits (the Limits tab and "apply fallback
limits") go through here. Each one locks the problem row, snapshots the **stored**
limits (the problem's own columns and every per-language override row), applies the
change, creates the rejudge batch for the affected submissions, and records
``LIMITS_CHANGED`` -- all in the caller's transaction.

The event is keyed to what was stored, not to the effective limits: a new fallback
that every language overrides, or an override set equal to the inherited value,
changes nothing effective and creates no batch, yet it is a change to the contest's
judging configuration, so it is recorded.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.services.problem_editor_save import lock_problem_row
from web.models import Contest, ContestEvent, Language, Problem, ProblemLanguageLimit, UberAdmin, User
from web.models.problem import ProblemLimitChangeBatch
from web.services.contest_event_service import record_contest_event

from .language_limits import (
    apply_fallback_limits,
    changed_effective_limits,
    effective_limits_for_language,
    get_language_limits_map,
    problem_fallback_limits,
    submitted_language_limits,
    upsert_language_limits,
)
from .limit_batches import create_problem_limit_change_batch
from .models import EffectiveProblemLimits

_FALLBACK_COLUMNS = ("time_limit_ms", "memory_limit_kb", "pids_limit", "output_limit_in_bytes")
_OVERRIDE_COLUMNS = (*_FALLBACK_COLUMNS, "repetitions")

Values = dict[str, int | None]


@dataclass(frozen=True, slots=True)
class StoredLimits:
    """The limits a problem stores: its own columns and its per-language override rows."""

    fallback: Values
    overrides: dict[str, Values]


@dataclass(frozen=True, slots=True)
class FallbackChange:
    """Outcome of applying fallback limits: whether anything was applied, and the batch."""

    applied: bool
    batch: ProblemLimitChangeBatch | None


async def _lock_problem(session: AsyncSession, problem: Problem) -> None:
    """Take the problem's Save lock (idempotent within a transaction) and re-read its columns."""
    await lock_problem_row(session, "contest", problem.id)
    await session.refresh(problem)


async def stored_limits(session: AsyncSession, problem: Problem, *, lock: bool = False) -> StoredLimits:
    """Copy the problem's stored limits (values, not ORM rows, so a rewrite cannot change them).

    Args:
        session: Database session.
        problem: The problem, locked.
        lock: Also lock the override rows ``FOR UPDATE``. The autojudge's profiling
            completion updates an existing override row without taking the problem
            lock, so the "before" snapshot locks the rows it read: a late profiling
            result then waits for this save instead of landing between the two
            snapshots and being recorded as the admin's change.

    Returns:
        The stored fallback and override values.
    """
    query = (
        select(ProblemLanguageLimit)
        .where(ProblemLanguageLimit.problem_id == problem.id)
        .execution_options(populate_existing=True)
    )
    rows = await session.execute(query.with_for_update() if lock else query)
    overrides = {
        row.language_id: {column: getattr(row, column) for column in _OVERRIDE_COLUMNS} for row in rows.scalars()
    }
    return StoredLimits(
        fallback={column: getattr(problem, column) for column in _FALLBACK_COLUMNS},
        overrides=overrides,
    )


def _effective_by_language(
    problem: Problem, languages: list[Language], overrides: Mapping[str, ProblemLanguageLimit]
) -> dict[str, EffectiveProblemLimits]:
    """Return each language's effective limits from the problem's current columns."""
    return {language.id: effective_limits_for_language(problem, overrides.get(language.id)) for language in languages}


def _stored_diff(before: StoredLimits, after: StoredLimits) -> tuple[dict[str, Any], dict[str, Any]]:
    fallback = {
        column: {"old": before.fallback[column], "new": after.fallback[column]}
        for column in _FALLBACK_COLUMNS
        if before.fallback[column] != after.fallback[column]
    }
    overrides: dict[str, Any] = {}
    for language_id in sorted(set(before.overrides) | set(after.overrides)):
        old, new = before.overrides.get(language_id), after.overrides.get(language_id)
        if old == new:
            continue
        change = "added" if old is None else "removed" if new is None else "changed"
        overrides[language_id] = {"change": change, "old": old, "new": new}
    return fallback, overrides


async def record_limits_change(
    session: AsyncSession,
    contest: Contest,
    problem: Problem,
    actor: User | UberAdmin,
    *,
    before: StoredLimits,
    after: StoredLimits,
    effective_languages: list[str],
    batch: ProblemLimitChangeBatch | None,
) -> ContestEvent | None:
    """Record ``LIMITS_CHANGED`` when any stored value differs.

    Args:
        session: The request session.
        contest: The contest.
        problem: The problem whose limits changed.
        actor: Who changed them.
        before: Stored limits before the change.
        after: Stored limits after the change.
        effective_languages: Languages whose effective limits changed.
        batch: The rejudge batch created for affected submissions, if any.

    Returns:
        The event, or ``None`` when nothing stored changed or the contest has not started.
    """
    fallback, overrides = _stored_diff(before, after)
    if not fallback and not overrides:
        return None
    return await record_contest_event(
        session,
        contest,
        ContestEventKind.LIMITS_CHANGED,
        actor=actor,
        public={
            "fallback": fallback,
            "overrides": overrides,
            "effective_languages": sorted(effective_languages),
            "affected": batch is not None,
        },
        staff={"batch_id": batch.id if batch is not None else None},
        reason_category=ContestEventReasonCategory.LIMITS,
        problem_id=problem.id,
    )


async def apply_limits_tab_change(
    session: AsyncSession,
    contest: Contest,
    problem: Problem,
    actor: User | UberAdmin,
    *,
    languages: list[Language],
    form: Mapping[str, Any],
) -> ProblemLimitChangeBatch | None:
    """Save the posted per-language limits, create the rejudge batch, and record the change.

    Args:
        session: The request session; the caller commits.
        contest: The contest.
        problem: The problem being edited.
        actor: Who saves.
        languages: The contest languages.
        form: The posted Limits-tab form.

    Returns:
        The batch of affected submissions, or ``None`` when none is affected.
    """
    await _lock_problem(session, problem)
    before = await stored_limits(session, problem, lock=True)
    existing = await get_language_limits_map(session, problem)
    fallback = problem_fallback_limits(problem)
    submitted = submitted_language_limits(languages, form, existing)
    changed = changed_effective_limits(
        problem,
        languages,
        before_overrides=existing,
        after_overrides=submitted,
        before_fallback=fallback,
        after_fallback=fallback,
    )
    await upsert_language_limits(session, problem, submitted)
    batch = await create_problem_limit_change_batch(session, contest, problem, actor, changed)
    reread = await stored_limits(session, problem)
    # Only the languages this save could have written: a profiling run inserting an
    # override for another language meanwhile is not this admin's change.
    written = set(before.overrides) | set(submitted)
    after = StoredLimits(
        fallback=reread.fallback,
        overrides={language: values for language, values in reread.overrides.items() if language in written},
    )
    await record_limits_change(
        session, contest, problem, actor, before=before, after=after, effective_languages=list(changed), batch=batch
    )
    return batch


async def apply_fallback_limit_change(
    session: AsyncSession,
    contest: Contest,
    problem: Problem,
    actor: User | UberAdmin,
    *,
    languages: list[Language],
) -> FallbackChange:
    """Copy per-language maxima into the fallback limits, create the batch, and record the change.

    Args:
        session: The request session; the caller commits.
        contest: The contest.
        problem: The problem.
        actor: Who applies.
        languages: The contest languages.

    Returns:
        Whether fallback limits were applied (``False`` when the problem has no
        per-language limits) and the batch of affected submissions.
    """
    await _lock_problem(session, problem)
    before = await stored_limits(session, problem, lock=True)
    existing = await get_language_limits_map(session, problem)
    # Effective limits are computed before and after the mutation: an override whose
    # output limit is NULL inherits the problem's, so its effective limit changes with
    # the fallback even though the override row does not.
    before_effective = _effective_by_language(problem, languages, existing)
    if not await apply_fallback_limits(session, problem):
        return FallbackChange(applied=False, batch=None)
    after_effective = _effective_by_language(problem, languages, existing)
    changed = {
        language_id: (
            "fallback" if existing.get(language_id) is None else "explicit",
            old,
            after_effective[language_id],
        )
        for language_id, old in before_effective.items()
        if old != after_effective[language_id]
    }
    batch = await create_problem_limit_change_batch(session, contest, problem, actor, changed)
    # This save writes no override row, so the overrides of the "after" snapshot are
    # the locked "before" ones: nothing concurrent can be attributed to this admin.
    after = StoredLimits(
        fallback={column: getattr(problem, column) for column in _FALLBACK_COLUMNS},
        overrides=before.overrides,
    )
    await record_limits_change(
        session, contest, problem, actor, before=before, after=after, effective_languages=list(changed), batch=batch
    )
    return FallbackChange(applied=True, batch=batch)
