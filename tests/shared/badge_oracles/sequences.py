#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Oracle: THIS_IS_THE_WAY, LOCO_CODER and the language tiers as at ``4d31f19a``.

Each read the evaluated users' rows in its own query; #322 feeds them from the
page's one streamed history read.
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_submission_judgments as _judgments
from shared.db_schema.arena import arena_submissions as _submissions
from shared.enumerations import ArenaBadge, JudgmentStatus, Verdict
from shared.services.arena_badge_data import AcEvent, NonAcEvent, ac_join, as_utc
from shared.services.arena_badge_writer import BadgeAwards
from shared.services.arena_query_helpers import active_arena_judgment_subquery

_LANGUAGE_THRESHOLDS: tuple[tuple[int, ArenaBadge], ...] = (
    (3, ArenaBadge.LANGUAGES_3),
    (5, ArenaBadge.LANGUAGES_5),
    (10, ArenaBadge.LANGUAGES_10),
)


async def award_languages(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive the distinct-language badges for affected ``(user, problem)`` pairs.

    The submissions are walked in ``(created_at, id)`` order rather than counted
    in SQL, so each badge can be anchored to the AC that first brought the pair's
    distinct-language count up to the threshold.
    """
    pairs = {(e.user_id, e.problem_id) for e in events}
    if not pairs:
        return {}

    user_ids = {user_id for user_id, _ in pairs}
    problem_ids = {problem_id for _, problem_id in pairs}
    active = active_arena_judgment_subquery()
    rows = (
        await session.execute(
            select(
                _submissions.c.user_id,
                _submissions.c.problem_id,
                _submissions.c.language_id,
                _submissions.c.id,
            )
            .select_from(ac_join(active))
            .where(_submissions.c.user_id.in_(user_ids), _submissions.c.problem_id.in_(problem_ids))
            .order_by(_submissions.c.created_at, _submissions.c.id)
        )
    ).all()

    seen_languages: dict[tuple[str, str], set[str]] = defaultdict(set)
    # (user, badge) -> the submission that first reached the threshold. A user
    # who crosses the same threshold on two problems keeps the earlier crossing,
    # since the rows arrive in canonical (created_at, id) order.
    crossings: BadgeAwards = {}
    for row in rows:
        pair = (row.user_id, row.problem_id)
        if pair not in pairs:
            continue
        seen_languages[pair].add(row.language_id)
        for threshold, badge in _LANGUAGE_THRESHOLDS:
            if len(seen_languages[pair]) == threshold:
                crossings.setdefault((row.user_id, badge), row.id)
    return crossings


_THIS_IS_THE_WAY_RUN = 15
_LOCOCODER_COUNT = 3
_LOCOCODER_WINDOW_SECONDS = 90


async def award_this_is_the_way(session: AsyncSession, events: list[AcEvent]) -> BadgeAwards:
    """Derive THIS_IS_THE_WAY for a 15-AC run over distinct problems.

    Anchored to the 15th AC of the run -- the submission that completed it.
    """
    user_ids = {e.user_id for e in events}
    if not user_ids:
        return {}

    active = active_arena_judgment_subquery()
    rows = (
        await session.execute(
            select(
                _submissions.c.user_id,
                _submissions.c.problem_id,
                _submissions.c.id,
                _submissions.c.created_at,
                _judgments.c.final_verdict,
            )
            .select_from(
                _submissions.join(active, active.c.submission_id == _submissions.c.id).join(
                    _judgments,
                    and_(
                        _judgments.c.submission_id == _submissions.c.id,
                        _judgments.c.created_at == active.c.max_created_at,
                    ),
                )
            )
            .where(
                _submissions.c.user_id.in_(user_ids),
                _judgments.c.status == JudgmentStatus.DONE.value,
                _judgments.c.final_verdict.isnot(None),
            )
            .order_by(_submissions.c.user_id, _submissions.c.created_at, _submissions.c.id)
        )
    ).all()

    run_problems: dict[str, set[str]] = defaultdict(set)
    run_lengths: dict[str, int] = defaultdict(int)
    qualified: dict[str, str] = {}
    for row in rows:
        if row.user_id in qualified:
            continue
        if row.final_verdict == Verdict.AC.value and row.problem_id not in run_problems[row.user_id]:
            run_problems[row.user_id].add(row.problem_id)
            run_lengths[row.user_id] += 1
        elif row.final_verdict == Verdict.AC.value:
            run_problems[row.user_id] = {row.problem_id}
            run_lengths[row.user_id] = 1
        else:
            run_problems[row.user_id].clear()
            run_lengths[row.user_id] = 0

        if run_lengths[row.user_id] >= _THIS_IS_THE_WAY_RUN:
            qualified[row.user_id] = row.id

    return {(user_id, ArenaBadge.THIS_IS_THE_WAY): submission_id for user_id, submission_id in qualified.items()}


def lococoder_awards(events: list[NonAcEvent]) -> BadgeAwards:
    """Derive LOCO_CODER for 3 non-AC verdicts on one problem within 90 seconds.

    Anchored to the third submission in the window -- the one that closed it.
    Unlike every other badge, that submission is not Accepted, which is exactly
    what the badge records. A user who closed a window on several problems is
    anchored to the earliest such submission.
    """
    grouped: dict[tuple[str, str], list[NonAcEvent]] = defaultdict(list)
    for event in events:
        grouped[(event.user_id, event.problem_id)].append(event)

    awards: BadgeAwards = {}
    closed: dict[str, tuple[datetime, str]] = {}
    window = timedelta(seconds=_LOCOCODER_WINDOW_SECONDS)
    for (user_id, _), rows in grouped.items():
        recent: deque[NonAcEvent] = deque()
        for row in sorted(rows, key=lambda e: (as_utc(e.created_at), e.submission_id)):
            recent.append(row)
            while as_utc(row.created_at) - as_utc(recent[0].created_at) > window:
                recent.popleft()
            if len(recent) >= _LOCOCODER_COUNT:
                key = (as_utc(row.created_at), row.submission_id)
                if user_id not in closed or key < closed[user_id]:
                    closed[user_id] = key
                    awards[(user_id, ArenaBadge.LOCO_CODER)] = row.submission_id
                break
    return awards
