#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Complete per-user submission history for the effort badge rules.

The effort badges (time of day, streak-like windows, adjacency, diversity, list
quality) judge a user's whole history rather than one event, and several of them
must see attempts that have no verdict yet. The loader therefore reads *every*
submission of the requested users, outer-joined to its single active judgment, so
a pending or unjudged attempt is present with ``verdict=None``.

Rows are ordered ``(created_at, id)``, the canonical order of the badge ledger.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submissions as _submissions
from shared.db_schema.arena import arena_users as _users
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.arena_badge_data import as_utc
from shared.services.arena_query_helpers import single_active_arena_judgment_subquery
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


async def load_user_attempts(session: AsyncSession, user_ids: set[str]) -> dict[str, list[Attempt]]:
    """Load every submission of ``user_ids`` in ``(created_at, id)`` order.

    A verdict is reported only for a DONE judgment; pending, failed and unjudged
    attempts carry ``verdict=None`` so rules can treat them as "no AC".

    Args:
        session: Active async session.
        user_ids: Users whose full history is wanted.

    Returns:
        Attempts per user, each list sorted canonically. Users without
        submissions are absent.
    """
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
