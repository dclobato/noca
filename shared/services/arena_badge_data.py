#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Data access for the Arena badge-assignment loop.

Holds the cursor/state row access, the Accepted-submission batch query, the
per-(user, problem) history loader, and the anchor-resolution helpers. Kept
separate from the rule evaluators (``arena_badge_rules``), the desired-state
writer (``arena_badge_writer``), and the orchestration (``arena_badges``) so
each module stays small and focused.

Nothing here writes to ``arena_user_badges``: the rules return the badges they
derive and ``arena_badge_writer`` owns every statement against the ledger.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Join, Row, Select, and_, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from shared.db_schema.arena import arena_badge_cycle_state
from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_users as _users
from shared.db_schema.arena.arena_badge_cycle_state import BADGE_CYCLE_STATE_ID
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_query_helpers import active_arena_judgment_subquery, single_active_arena_judgment_subquery
from shared.services.user_timezone import timezone_name_for_country

# One row of a user's submission history: (created_at, submission_id, final_verdict).
PairHistory = dict[tuple[str, str], list[tuple[datetime, str, str | None]]]

# Bound on one IN list of users or problems, far below asyncpg's 32,767 parameters.
LIST_CHUNK = 1000


def chunked(values: list[str]) -> list[list[str]]:
    """Split ``values`` into lists of at most :data:`LIST_CHUNK`."""
    return [values[start : start + LIST_CHUNK] for start in range(0, len(values), LIST_CHUNK)]


def fits_one_chunk(values: Collection[str]) -> bool:
    """Return whether ``values`` can be bound as one IN list of at most :data:`LIST_CHUNK`."""
    return len(values) <= LIST_CHUNK


@dataclass(frozen=True)
class AcEvent:
    """One Accepted submission to evaluate for badges."""

    user_id: str
    problem_id: str
    problem_set_id: str | None
    submission_id: str
    created_at: datetime
    finished_at: datetime
    wall_ms: int | None
    memory_kb: int | None
    country_code: str | None
    subdivision_code: str | None


@dataclass(frozen=True)
class NonAcEvent:
    """One non-Accepted submission to evaluate for burst-style badges."""

    user_id: str
    problem_id: str
    submission_id: str
    created_at: datetime
    finished_at: datetime


def as_utc(value: datetime) -> datetime:
    """Return ``value`` as a UTC-aware datetime (assume UTC when naive)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def timezone_name(event: AcEvent) -> str:
    """Resolve the IANA timezone name for an event's submitter."""
    return timezone_name_for_country(event.country_code, event.subdivision_code)


def _dialect_name(session: AsyncSession) -> str:
    """Return the SQL dialect name backing the session."""
    return str(session.get_bind().dialect.name)


def ac_join(active: Subquery) -> Join:
    """Return the submissions⋈active-judgment join filtered to Accepted, DONE rows."""
    return _submissions.join(active, active.c.submission_id == _submissions.c.id).join(
        _judgments,
        and_(
            _judgments.c.submission_id == _submissions.c.id,
            _judgments.c.created_at == active.c.max_created_at,
            _judgments.c.final_verdict == Verdict.AC.value,
            _judgments.c.status == JudgmentStatus.DONE.value,
        ),
    )


def user_submissions(user_ids: Collection[str]) -> Select[tuple[str]]:
    """Return a select of the ids of ``user_ids``' submissions, to scope a judgment subquery."""
    return select(_submissions.c.id).where(_submissions.c.user_id.in_(list(user_ids)))


async def fetch_ac_events(
    session: AsyncSession,
    full_reconcile: bool,
    watermark: datetime | None,
    lookback_seconds: int,
) -> list[AcEvent]:
    """Load the Accepted submissions to evaluate, ordered by (created_at, id)."""
    active = active_arena_judgment_subquery()
    stmt = (
        select(
            _submissions.c.id,
            _submissions.c.user_id,
            _submissions.c.problem_id,
            _submissions.c.problem_set_id,
            _submissions.c.created_at,
            _judgments.c.finished_at,
            _judgments.c.max_wall_time_ms,
            _judgments.c.max_memory_kb,
            _users.c.country_code,
            _users.c.subdivision_code,
        )
        .select_from(ac_join(active).join(_users, _users.c.id == _submissions.c.user_id))
        .where(_judgments.c.finished_at.isnot(None))
        .order_by(_submissions.c.created_at, _submissions.c.id)
    )
    if not full_reconcile and watermark is not None:
        stmt = stmt.where(_judgments.c.finished_at >= watermark - timedelta(seconds=lookback_seconds))
    rows = (await session.execute(stmt)).all()
    return [
        AcEvent(
            user_id=r.user_id,
            problem_id=r.problem_id,
            problem_set_id=r.problem_set_id,
            submission_id=r.id,
            created_at=as_utc(r.created_at),
            finished_at=as_utc(r.finished_at),
            wall_ms=r.max_wall_time_ms,
            memory_kb=r.max_memory_kb,
            country_code=r.country_code,
            subdivision_code=r.subdivision_code,
        )
        for r in rows
    ]


async def fetch_recent_non_ac_submissions(
    session: AsyncSession,
    full_reconcile: bool,
    watermark: datetime | None,
    lookback_seconds: int,
) -> list[NonAcEvent]:
    """Load non-AC DONE submissions to evaluate, ordered by (created_at, id)."""
    active = active_arena_judgment_subquery()
    stmt = (
        select(
            _submissions.c.id,
            _submissions.c.user_id,
            _submissions.c.problem_id,
            _submissions.c.created_at,
            _judgments.c.finished_at,
        )
        .select_from(
            _submissions.join(active, active.c.submission_id == _submissions.c.id).join(
                _judgments,
                and_(
                    _judgments.c.submission_id == _submissions.c.id,
                    _judgments.c.created_at == active.c.max_created_at,
                    _judgments.c.final_verdict != Verdict.AC.value,
                    _judgments.c.status == JudgmentStatus.DONE.value,
                ),
            )
        )
        .where(_judgments.c.finished_at.isnot(None), _judgments.c.final_verdict.isnot(None))
        .order_by(_submissions.c.created_at, _submissions.c.id)
    )
    if not full_reconcile and watermark is not None:
        stmt = stmt.where(_judgments.c.finished_at >= watermark - timedelta(seconds=lookback_seconds))
    rows = (await session.execute(stmt)).all()
    return [
        NonAcEvent(
            user_id=r.user_id,
            problem_id=r.problem_id,
            submission_id=r.id,
            created_at=as_utc(r.created_at),
            finished_at=as_utc(r.finished_at),
        )
        for r in rows
    ]


async def load_pair_history(session: AsyncSession, events: list[AcEvent]) -> PairHistory:
    """Load active-judged submission history for each (user, problem) in the batch.

    Each submission appears once, with the verdict of its single active judgment:
    the newest non-superseded one, the judgment id breaking a ``created_at`` tie
    (``single_active_arena_judgment_subquery``, the selection SYNTAX_SLAYER uses).
    Joining back on ``max(created_at)`` instead returned one row per tied judgment,
    superseded ones included, in no defined order, so BUG_KILLER and TRIMMER
    (``prior[-1]``) varied between runs and NEVER_GIVE_UP and BIT_SCRUBBER counted
    tied rows (#324). A submission with no non-superseded judgment is not part of
    the history; an unfinished current judgment contributes no verdict.

    The scope is a CTE so the user and problem lists are bound once, for both the
    judgment window and the outer select. Users are read in chunks of
    :data:`LIST_CHUNK`, and the problem list narrows the scope only while it fits
    one chunk; past that the user's other pairs are read and dropped here, so no
    statement binds more than two chunks (#322). Each pair's rows come back in
    ``(created_at, id)`` order.
    """
    pairs = {(e.user_id, e.problem_id) for e in events}
    problem_ids = sorted({problem_id for _, problem_id in pairs})
    narrow = fits_one_chunk(problem_ids)
    history: PairHistory = defaultdict(list)
    for chunk in chunked(sorted({user_id for user_id, _ in pairs})):
        criteria = [_submissions.c.user_id.in_(chunk)]
        if narrow:
            criteria.append(_submissions.c.problem_id.in_(problem_ids))
        scope = (
            select(_submissions.c.id, _submissions.c.user_id, _submissions.c.problem_id, _submissions.c.created_at)
            .where(*criteria)
            .cte("pair_scope")
        )
        judgment = single_active_arena_judgment_subquery(select(scope.c.id))
        rows = (
            await session.execute(
                select(scope.c.user_id, scope.c.problem_id, scope.c.id, scope.c.created_at, judgment.c.final_verdict)
                .select_from(scope.join(judgment, judgment.c.submission_id == scope.c.id))
                .order_by(scope.c.created_at, scope.c.id)
            )
        ).all()
        for row in rows:
            key = (row.user_id, row.problem_id)
            if key in pairs:
                history[key].append((as_utc(row.created_at), row.id, row.final_verdict))
    return history


def first_ac_anchor_select(*criteria: ColumnElement[bool]) -> Subquery:
    """Return the earliest still-Accepted submission per ``(user, problem)`` as a subquery.

    The rows are ``ac_join``'s -- each submission's newest non-superseded
    judgments, DONE and AC, with no ``finished_at`` filter -- ranked by the
    canonical ``(created_at, id)`` within each pair, and only the first is kept.
    A submission with tied AC judgments appears twice in ``ac_join`` but is the
    same anchor either way. ``criteria`` filter the submissions before ranking;
    since the ranking is per pair, a filter on the user or the problem never
    changes the anchor of a pair it keeps.

    Returns:
        Subquery with ``user_id``, ``problem_id`` and ``submission_id``.
    """
    active = active_arena_judgment_subquery()
    ranked = (
        select(
            _submissions.c.user_id,
            _submissions.c.problem_id,
            _submissions.c.id.label("submission_id"),
            func.row_number()
            .over(
                partition_by=(_submissions.c.user_id, _submissions.c.problem_id),
                order_by=(_submissions.c.created_at, _submissions.c.id),
            )
            .label("place"),
        )
        .select_from(ac_join(active))
        .where(*criteria)
        .subquery()
    )
    return select(ranked.c.user_id, ranked.c.problem_id, ranked.c.submission_id).where(ranked.c.place == 1).subquery()


async def load_first_ac_submissions(session: AsyncSession, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Return the earliest still-Accepted submission for each ``(user, problem)`` pair.

    The rules that read ``arena_problem_solvers`` -- FIRST_SOLVER, FULL_CLEAR
    and ROCK_CRACKER -- know *that* a user solved a problem but not with which
    submission, because that table stores only ``solved_at``. This resolves the
    anchor for them in one batch query rather than one lookup per pair, through
    :func:`first_ac_anchor_select`, so one row per pair comes back rather than
    every AC of it.

    Ordering is the canonical ``(created_at, id)``, so the anchor matches the one
    the per-submission evaluator would have chosen for the same pair.

    Args:
        session: Active async session.
        pairs: The ``(user_id, problem_id)`` pairs to resolve.

    Returns:
        Anchor submission id per pair; a pair with no live AC is absent.
    """
    if not pairs:
        return {}
    anchor = first_ac_anchor_select(
        _submissions.c.user_id.in_({user_id for user_id, _ in pairs}),
        _submissions.c.problem_id.in_({problem_id for _, problem_id in pairs}),
    )
    rows = (await session.execute(select(anchor.c.user_id, anchor.c.problem_id, anchor.c.submission_id))).all()
    return {
        (user_id, problem_id): submission_id
        for user_id, problem_id, submission_id in rows
        if (user_id, problem_id) in pairs
    }


async def load_state_for_update(session: AsyncSession, now: datetime) -> Row[Any] | None:
    """Ensure the singleton state row exists and lock it for this cycle."""
    insert = sqlite_insert if _dialect_name(session) == "sqlite" else pg_insert
    await session.execute(
        insert(arena_badge_cycle_state)
        .values(id=BADGE_CYCLE_STATE_ID, updated_at=now)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    return (
        await session.execute(
            select(arena_badge_cycle_state)
            .where(arena_badge_cycle_state.c.id == BADGE_CYCLE_STATE_ID)
            .with_for_update()
        )
    ).first()


async def save_state(
    session: AsyncSession, now: datetime, last_processed: datetime | None, full_reconcile: bool
) -> None:
    """Persist the watermark and (on reconcile) the reconciliation timestamp."""
    values: dict[str, object] = {"last_processed_at": last_processed, "updated_at": now}
    if full_reconcile:
        values["last_reconciled_at"] = now
    await session.execute(
        update(arena_badge_cycle_state).where(arena_badge_cycle_state.c.id == BADGE_CYCLE_STATE_ID).values(**values)
    )
