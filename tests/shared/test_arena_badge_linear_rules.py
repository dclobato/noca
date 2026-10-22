#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The linear per-AC walk and the batched streaks against their frozen oracles (#322).

``per_ac_awards`` used to rescan a pair's whole history for every AC on it, and
``award_streaks`` ran a query and an upsert per user. Their replacements must
derive exactly the same badges -- and, for streaks, the same
``arena_user_ratings`` columns -- as the implementations frozen in
``tests/shared/badge_oracles``, over random histories with timestamp ties,
superseded and pending verdicts, duplicated events and several timezones.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_user_ratings, arena_users
from shared.enumerations import JudgmentStatus, Verdict
from shared.services import arena_badge_rules
from shared.services.arena_badge_data import AcEvent, PairHistory, fetch_ac_events
from shared.services.arena_badge_rules import award_streaks
from shared.services.arena_badges import per_ac_awards
from tests.shared.badge_oracles import per_ac as per_ac_oracle
from tests.shared.badge_oracles import streaks as streaks_oracle
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401
from tests.shared.test_arena_badge_tied_judgments import _new_pair, _submission

_BASE = datetime(2026, 3, 6, 21, 0, tzinfo=UTC)  # a Friday evening, so weekends and nights occur
_VERDICTS = (Verdict.AC, Verdict.WA, Verdict.TLE, Verdict.MLE, Verdict.RE, Verdict.PE, Verdict.CE)
_PLACES = ((None, None), ("BR", "BR-SP"), ("JP", None), ("CA", "CA-NL"), ("US", "US-CA"))


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


def _random_corpus(rng: random.Random) -> tuple[list[AcEvent], PairHistory]:
    """Build events and a pair history shaped like ``fetch_ac_events`` and ``load_pair_history``."""
    history: PairHistory = {}
    events: list[AcEvent] = []
    for _ in range(rng.randint(1, 4)):
        user_id = str(uuid.uuid4())
        country, subdivision = rng.choice(_PLACES)
        for _ in range(rng.randint(1, 4)):
            problem_id = str(uuid.uuid4())
            rows: list[tuple[datetime, str, str | None]] = []
            for _ in range(rng.randint(0, 14)):
                # Few distinct instants, so equal created_at values are common.
                created = _BASE + timedelta(hours=rng.choice((0, 1, 3, 7, 26, 50, 75)))
                verdict = rng.choice((*_VERDICTS, *[Verdict.WA] * 4, None))  # None: pending or unjudged
                rows.append((created, str(uuid.uuid4()), verdict.value if verdict else None))
            rows.sort(key=lambda row: (row[0], row[1]))
            history[(user_id, problem_id)] = rows

            template = AcEvent(user_id, problem_id, None, "", _BASE, _BASE, None, None, country, subdivision)
            for created, submission_id, verdict in rows:
                # An AC row is an event; a tied judgment can also make a row whose
                # single active verdict is not AC an event, possibly more than once.
                if verdict == Verdict.AC.value or rng.random() < 0.1:
                    accepted = replace(template, submission_id=submission_id, created_at=created, finished_at=created)
                    events.extend([accepted] * rng.choice((1, 1, 1, 2)))
            if rng.random() < 0.2:  # an event whose submission is outside the loaded history
                created = _BASE + timedelta(hours=rng.choice((0, 3, 50)))
                events.append(
                    replace(template, submission_id=str(uuid.uuid4()), created_at=created, finished_at=created)
                )
    events.sort(key=lambda e: (e.created_at, e.submission_id))
    return events, history


@pytest.mark.parametrize("seed", range(400))
def test_per_ac_awards_match_the_oracle(seed: int) -> None:
    events, history = _random_corpus(random.Random(seed))
    assert per_ac_awards(events, history) == per_ac_oracle.per_ac_awards(events, history)


async def _random_accepts(session: AsyncSession, rng: random.Random, users: int) -> list[str]:
    """Insert ``users`` users with random Accepted (and some non-AC) submissions over two months."""
    user_ids = []
    for _ in range(users):
        pair = await _new_pair(session)
        country, subdivision = rng.choice(_PLACES)
        await session.execute(
            update(arena_users)
            .where(arena_users.c.id == pair[0])
            .values(country_code=country, subdivision_code=subdivision)
        )
        day = 0
        for _ in range(rng.randint(0, 25)):
            day += rng.choice((0, 1, 1, 1, 2, 5))
            when = _BASE + timedelta(days=day, hours=rng.choice((0, 2, 4, 9, 13)))
            verdict = Verdict.AC if rng.random() < 0.85 else Verdict.WA
            judgments = [(JudgmentStatus.DONE, verdict, when, "low")]
            if rng.random() < 0.15:  # a tied AC duplicate: ac_join returns the submission twice
                judgments.append((JudgmentStatus.DONE, Verdict.AC, when, "high"))
            await _submission(session, pair, when, judgments)
        user_ids.append(pair[0])
    return user_ids


async def _ratings(session: AsyncSession, user_ids: list[str]) -> dict[str, tuple[Any, ...]]:
    """Return the streak columns per user."""
    rows = (
        await session.execute(
            select(
                arena_user_ratings.c.user_id,
                arena_user_ratings.c.current_streak,
                arena_user_ratings.c.last_ac_date,
                arena_user_ratings.c.longest_streak,
            ).where(arena_user_ratings.c.user_id.in_(user_ids))
        )
    ).all()
    return {row.user_id: tuple(row[1:]) for row in rows}


async def _seed_ratings(session: AsyncSession, user_ids: list[str], rng: random.Random) -> None:
    """Reset the users' rating rows; some start with a longest streak the history cannot beat."""
    await session.execute(delete(arena_user_ratings).where(arena_user_ratings.c.user_id.in_(user_ids)))
    for user_id in user_ids[::2]:
        await session.execute(
            arena_user_ratings.insert().values(
                user_id=user_id, current_streak=1, last_ac_date=None, longest_streak=rng.choice((0, 400))
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(4))
async def test_award_streaks_match_the_oracle(db: AsyncSession, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    rng = random.Random(seed)
    user_ids = await _random_accepts(db, rng, users=7)
    events = [e for e in await fetch_ac_events(db, True, None, 0) if e.user_id in set(user_ids)]
    monkeypatch.setattr(arena_badge_rules, "_STREAK_USER_CHUNK", 3)  # 7 users -> three chunks

    await _seed_ratings(db, user_ids, random.Random(seed))
    upserts: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _many: bool) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO ARENA_USER_RATINGS"):
            upserts.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        awards = await award_streaks(db, events)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    ratings = await _ratings(db, user_ids)

    await _seed_ratings(db, user_ids, random.Random(seed))
    assert awards == await streaks_oracle.award_streaks(db, events)
    assert ratings == await _ratings(db, user_ids)
    assert len(upserts) <= 3
