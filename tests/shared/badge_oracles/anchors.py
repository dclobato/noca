#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle loaders: the full-pass events, histories and anchors as read at ``4d31f19a``.

The population oracles feed on these, so a later change to a production loader
cannot leak into the reference it is compared against.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Row, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_users as _users
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_badge_data import AcEvent, NonAcEvent, PairHistory, ac_join, as_utc
from shared.services.arena_query_helpers import active_arena_judgment_subquery, single_active_arena_judgment_subquery
from shared.services.user_timezone import timezone_name_for_country

_USER_CHUNK = 500


@dataclass(frozen=True)
class Attempt:
    """One submission with its current verdict, if any."""

    user_id: str
    problem_id: str
    submission_id: str
    created_at: datetime
    language_id: str
    problem_set_id: str | None
    verdict: str | None
    timezone: str

    @property
    def is_ac(self) -> bool:
        """Return True when the current judgment is a finished Accepted."""
        return self.verdict == Verdict.AC.value

    @property
    def key(self) -> tuple[datetime, str]:
        """Return the canonical ``(created_at, id)`` ordering key."""
        return self.created_at, self.submission_id


async def fetch_full_pass_events(session: AsyncSession) -> list[AcEvent]:
    """Load every Accepted submission a full pass evaluates, ordered by (created_at, id)."""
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


async def load_user_attempts(session: AsyncSession, user_ids: set[str]) -> dict[str, list[Attempt]]:
    """Load every submission of ``user_ids`` in ``(created_at, id)`` order."""
    history: dict[str, list[Attempt]] = defaultdict(list)
    ordered = sorted(user_ids)
    for start in range(0, len(ordered), _USER_CHUNK):
        chunk = ordered[start : start + _USER_CHUNK]
        scope = select(_submissions.c.id).where(_submissions.c.user_id.in_(chunk))
        judgment = single_active_arena_judgment_subquery(scope)
        rows = (
            await session.execute(
                select(
                    _submissions.c.user_id,
                    _submissions.c.problem_id,
                    _submissions.c.id,
                    _submissions.c.created_at,
                    _submissions.c.language_id,
                    _submissions.c.problem_set_id,
                    judgment.c.status,
                    judgment.c.final_verdict,
                    _users.c.country_code,
                    _users.c.subdivision_code,
                )
                .select_from(
                    _submissions.join(_users, _users.c.id == _submissions.c.user_id).outerjoin(
                        judgment, judgment.c.submission_id == _submissions.c.id
                    )
                )
                .where(_submissions.c.user_id.in_(chunk))
                .order_by(_submissions.c.created_at, _submissions.c.id)
            )
        ).all()
        for row in rows:
            done = row.status == JudgmentStatus.DONE.value
            history[row.user_id].append(
                Attempt(
                    user_id=row.user_id,
                    problem_id=row.problem_id,
                    submission_id=row.id,
                    created_at=as_utc(row.created_at),
                    language_id=row.language_id,
                    problem_set_id=row.problem_set_id,
                    verdict=row.final_verdict if done else None,
                    timezone=timezone_name_for_country(row.country_code, row.subdivision_code),
                )
            )
    return dict(history)


async def load_first_ac_submissions(session: AsyncSession, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Return the earliest still-Accepted submission for each ``(user, problem)`` pair."""
    if not pairs:
        return {}
    active = active_arena_judgment_subquery()
    rows = (
        await session.execute(
            select(_submissions.c.user_id, _submissions.c.problem_id, _submissions.c.id)
            .select_from(ac_join(active))
            .where(
                _submissions.c.user_id.in_({user_id for user_id, _ in pairs}),
                _submissions.c.problem_id.in_({problem_id for _, problem_id in pairs}),
            )
            .order_by(_submissions.c.created_at, _submissions.c.id)
        )
    ).all()
    first: dict[tuple[str, str], str] = {}
    for user_id, problem_id, submission_id in rows:
        key = (user_id, problem_id)
        if key in pairs and key not in first:
            first[key] = submission_id
    return first


async def fetch_all_ac_metrics(session: AsyncSession) -> list[Row[Any]]:
    """Return every AC with its problem, submitter, metrics, and identity."""
    active = active_arena_judgment_subquery()
    return list(
        (
            await session.execute(
                select(
                    _submissions.c.problem_id,
                    _submissions.c.user_id,
                    _submissions.c.id.label("submission_id"),
                    _submissions.c.created_at,
                    _judgments.c.max_wall_time_ms,
                    _judgments.c.max_memory_kb,
                ).select_from(ac_join(active))
            )
        ).all()
    )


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
    judgment window and the outer select.
    """
    user_ids = {e.user_id for e in events}
    problem_ids = {e.problem_id for e in events}
    pairs = {(e.user_id, e.problem_id) for e in events}
    scope = (
        select(_submissions.c.id, _submissions.c.user_id, _submissions.c.problem_id, _submissions.c.created_at)
        .where(_submissions.c.user_id.in_(user_ids), _submissions.c.problem_id.in_(problem_ids))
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
    history: PairHistory = defaultdict(list)
    for row in rows:
        key = (row.user_id, row.problem_id)
        if key in pairs:
            history[key].append((as_utc(row.created_at), row.id, row.final_verdict))
    return history
