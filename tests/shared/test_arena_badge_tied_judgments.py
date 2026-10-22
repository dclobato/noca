#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tied judgments in the per-AC history (#324).

``load_pair_history`` gives each earlier submission on a problem exactly one
verdict: that of its single active judgment, the newest non-superseded one with
the judgment id breaking a ``created_at`` tie. BUG_KILLER and TRIMMER read the
last earlier verdict, NEVER_GIVE_UP counts WAs, and BIT_SCRUBBER looks for any
TLE/MLE, so a duplicated or superseded row used to change all four.

Each behavioral case runs on SQLite and on a real PostgreSQL database, where the
order of tied rows was observed to vary between runs.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import languages
from shared.db_schema.arena import (
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
    arena_users,
)
from shared.enumerations import ArenaBadge, JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.arena_badge_data import AcEvent, fetch_ac_events, load_pair_history
from shared.services.arena_badges import compute_badge_awards, per_ac_awards
from tests.shared.test_arena_badge_anchor_postgresql import postgres_badge_session  # noqa: F401

pytestmark = pytest.mark.asyncio

_T0 = datetime(2026, 6, 22, 12, 0, tzinfo=UTC)
_AC_AT = _T0 + timedelta(hours=1)

# (status, final verdict, created_at, id rank): "low" ids sort before "high" ones.
JudgmentSpec = tuple[JudgmentStatus, Verdict | None, datetime, str]


@pytest.fixture(params=["sqlite", "postgresql"])
def db(request: pytest.FixtureRequest) -> AsyncSession:
    """Yield the SQLite session or the rolled-back PostgreSQL one."""
    name = "session" if request.param == "sqlite" else "postgres_badge_session"
    session: AsyncSession = request.getfixturevalue(name)
    return session


def _judgment_id(rank: str) -> str:
    """Return a unique judgment id that sorts by ``rank`` ("low" < "high")."""
    return ("0" if rank == "low" else "f") + str(uuid.uuid4())[1:]


async def _new_pair(session: AsyncSession) -> tuple[str, str, str]:
    """Insert a user, a language, and a problem owned by another user.

    Returns:
        Tuple of (user id, problem id, language id).
    """
    user_id, owner_id = str(uuid.uuid4()), str(uuid.uuid4())
    for account in (user_id, owner_id):
        await session.execute(
            arena_users.insert().values(
                id=account, nome="Tie User", email_normalizado=f"{account}@test.example", password_hash="x"
            )
        )
    language_id = f"badge-tie-{uuid.uuid4().hex[:8]}"
    await session.execute(
        languages.insert().values(
            id=language_id,
            name="Python 3.14",
            icon="python",
            compile_image="noca/judge-python3:compile",
            run_image="noca/judge-python3:run",
            compile_cmd=["python3", "-m", "py_compile", "/sandbox/source.py"],
            run_cmd=["python3", "-u", "/sandbox/source.py"],
            source_filename="source.py",
            artifact_path="/sandbox/source.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
        )
    )
    problem_id = str(uuid.uuid4())
    await session.execute(
        arena_problems.insert().values(
            id=problem_id,
            arena_number=int(uuid.uuid4().int % 1_000_000_000) + 1,
            title=f"Tie Problem {uuid.uuid4().hex[:8]}",
            owner_id=owner_id,
            problem_statement="<p>Echo.</p>",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    return user_id, problem_id, language_id


async def _submission(
    session: AsyncSession,
    pair: tuple[str, str, str],
    when: datetime,
    judgments: Sequence[JudgmentSpec],
) -> str:
    """Insert one submission with ``judgments`` in the given insertion order."""
    user_id, problem_id, language_id = pair
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id=language_id,
            source_code="int main(){}",
            source_hash=submission_id,
            source_size_bytes=12,
            created_at=when,
        )
    )
    for status, verdict, created_at, rank in judgments:
        finished = status in (JudgmentStatus.DONE, JudgmentStatus.SUPERSEDED)
        await session.execute(
            arena_submission_judgments.insert().values(
                id=_judgment_id(rank),
                submission_id=submission_id,
                status=status.value,
                autojudge_verdict=verdict.value if verdict else None,
                final_verdict=verdict.value if verdict else None,
                finished_at=created_at if finished else None,
                created_at=created_at,
            )
        )
    return submission_id


async def _accept(session: AsyncSession, pair: tuple[str, str, str], when: datetime = _AC_AT) -> str:
    """Insert the Accepted submission whose earlier history is under test."""
    return await _submission(session, pair, when, [(JudgmentStatus.DONE, Verdict.AC, when, "low")])


async def _user_events(session: AsyncSession, user_id: str) -> list[AcEvent]:
    """Return the full-reconcile AC events of one user."""
    return [e for e in await fetch_ac_events(session, True, None, 0) if e.user_id == user_id]


async def _per_ac_badges(session: AsyncSession, user_id: str) -> set[ArenaBadge]:
    """Run the per-AC rules over one user's events and return the badges earned."""
    events = await _user_events(session, user_id)
    return {badge for _, badge in per_ac_awards(events, await load_pair_history(session, events))}


async def _history(session: AsyncSession, pair: tuple[str, str, str]) -> list[tuple[str, str | None]]:
    """Return the loaded ``(submission id, verdict)`` history of one pair."""
    user_id, problem_id, _ = pair
    history = await load_pair_history(session, await _user_events(session, user_id))
    return [(submission_id, verdict) for _, submission_id, verdict in history[(user_id, problem_id)]]


@pytest.mark.parametrize(
    ("previous", "badge", "earned"),
    [
        ([(JudgmentStatus.DONE, Verdict.PE, _T0, "low"), (JudgmentStatus.SUPERSEDED, Verdict.AC, _T0, "high")],
         ArenaBadge.TRIMMER, True),
        ([(JudgmentStatus.SUPERSEDED, Verdict.PE, _T0, "high"), (JudgmentStatus.DONE, Verdict.AC, _T0, "low")],
         ArenaBadge.TRIMMER, False),
        ([(JudgmentStatus.DONE, Verdict.RE, _T0, "low"), (JudgmentStatus.SUPERSEDED, Verdict.AC, _T0, "high")],
         ArenaBadge.BUG_KILLER, True),
        ([(JudgmentStatus.SUPERSEDED, Verdict.RE, _T0, "high"), (JudgmentStatus.DONE, Verdict.AC, _T0, "low")],
         ArenaBadge.BUG_KILLER, False),
    ],
)  # fmt: skip
async def test_a_superseded_judgment_tied_with_the_active_one_never_decides(
    db: AsyncSession, previous: list[JudgmentSpec], badge: ArenaBadge, earned: bool
) -> None:
    pair = await _new_pair(db)
    await _submission(db, pair, _T0, previous)
    await _accept(db, pair)

    assert (badge in await _per_ac_badges(db, pair[0])) is earned


@pytest.mark.parametrize(("re_rank", "earned"), [("high", True), ("low", False)])
@pytest.mark.parametrize("reverse", [False, True])
async def test_two_done_judgments_tied_on_created_at_are_decided_by_judgment_id(
    db: AsyncSession, re_rank: str, earned: bool, reverse: bool
) -> None:
    ac_rank = "low" if re_rank == "high" else "high"
    previous = [(JudgmentStatus.DONE, Verdict.RE, _T0, re_rank), (JudgmentStatus.DONE, Verdict.AC, _T0, ac_rank)]
    pair = await _new_pair(db)
    await _submission(db, pair, _T0, previous[::-1] if reverse else previous)
    await _accept(db, pair)

    assert (ArenaBadge.BUG_KILLER in await _per_ac_badges(db, pair[0])) is earned


async def test_a_wrong_answer_with_tied_judgments_counts_once_for_never_give_up(db: AsyncSession) -> None:
    pair = await _new_pair(db)
    tied = [(JudgmentStatus.DONE, Verdict.WA, _T0, "low"), (JudgmentStatus.DONE, Verdict.WA, _T0, "high")]
    await _submission(db, pair, _T0, tied)
    for minute in range(1, 4):
        when = _T0 + timedelta(minutes=minute)
        await _submission(db, pair, when, [(JudgmentStatus.DONE, Verdict.WA, when, "low")])
    await _accept(db, pair)

    assert ArenaBadge.NEVER_GIVE_UP not in await _per_ac_badges(db, pair[0])

    fifth = _T0 + timedelta(minutes=5)
    await _submission(db, pair, fifth, [(JudgmentStatus.DONE, Verdict.WA, fifth, "low")])

    assert ArenaBadge.NEVER_GIVE_UP in await _per_ac_badges(db, pair[0])


async def test_a_superseded_time_limit_tied_with_the_active_judgment_is_not_bit_scrubber(db: AsyncSession) -> None:
    pair = await _new_pair(db)
    previous = [(JudgmentStatus.SUPERSEDED, Verdict.TLE, _T0, "high"), (JudgmentStatus.DONE, Verdict.WA, _T0, "low")]
    await _submission(db, pair, _T0, previous)
    await _accept(db, pair)

    assert ArenaBadge.BIT_SCRUBBER not in await _per_ac_badges(db, pair[0])


async def test_history_has_one_row_per_submission_and_skips_submissions_without_a_current_judgment(
    db: AsyncSession,
) -> None:
    pair = await _new_pair(db)
    tied = await _submission(
        db, pair, _T0, [(JudgmentStatus.DONE, Verdict.WA, _T0, "low"), (JudgmentStatus.DONE, Verdict.RE, _T0, "high")]
    )
    await _submission(db, pair, _T0 + timedelta(minutes=1), [])
    superseded_at = _T0 + timedelta(minutes=2)
    await _submission(db, pair, superseded_at, [(JudgmentStatus.SUPERSEDED, Verdict.RE, superseded_at, "low")])
    accepted = await _accept(db, pair)

    assert await _history(db, pair) == [(tied, Verdict.RE.value), (accepted, Verdict.AC.value)]


async def test_an_unfinished_newer_judgment_hides_the_older_verdict(db: AsyncSession) -> None:
    pair = await _new_pair(db)
    rejudging = [
        (JudgmentStatus.DONE, Verdict.RE, _T0, "high"),
        (JudgmentStatus.JUDGING, None, _T0 + timedelta(minutes=1), "low"),
    ]
    previous = await _submission(db, pair, _T0, rejudging)
    await _accept(db, pair)

    assert (await _history(db, pair))[0] == (previous, None)
    assert ArenaBadge.BUG_KILLER not in await _per_ac_badges(db, pair[0])


async def test_the_newest_judgment_wins_over_an_older_one_with_a_greater_id(db: AsyncSession) -> None:
    pair = await _new_pair(db)
    previous = [
        (JudgmentStatus.DONE, Verdict.AC, _T0, "high"),
        (JudgmentStatus.DONE, Verdict.RE, _T0 + timedelta(minutes=1), "low"),
    ]
    await _submission(db, pair, _T0, previous)
    await _accept(db, pair)

    assert ArenaBadge.BUG_KILLER in await _per_ac_badges(db, pair[0])


async def test_full_reconcile_anchors_trimmer_through_a_superseded_tie(session: AsyncSession) -> None:
    pair = await _new_pair(session)
    previous = [(JudgmentStatus.DONE, Verdict.PE, _T0, "low"), (JudgmentStatus.SUPERSEDED, Verdict.AC, _T0, "high")]
    await _submission(session, pair, _T0, previous)
    accepted = await _accept(session, pair)

    await compute_badge_awards(session, full_reconcile=True)

    anchor = (
        await session.execute(
            select(arena_user_badges.c.submission_id).where(
                arena_user_badges.c.user_id == pair[0], arena_user_badges.c.badge == ArenaBadge.TRIMMER.value
            )
        )
    ).scalar_one_or_none()
    assert anchor == accepted


def _events(users: int, problems: int) -> list[AcEvent]:
    """Build in-memory AC events spanning ``users`` users and ``problems`` problems."""
    return [
        AcEvent(
            user_id=f"user-{index}",
            problem_id=f"problem-{index % problems}",
            problem_set_id=None,
            submission_id=f"submission-{index}",
            created_at=_T0,
            finished_at=_T0,
            wall_ms=None,
            memory_kb=None,
            country_code=None,
            subdivision_code=None,
        )
        for index in range(max(users, problems))
    ]


async def _bound_parameters(session: AsyncSession, events: list[AcEvent]) -> int:
    """Return the parameters bound to the history statement for ``events``."""
    counts: list[int] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        if "pair_scope" in statement:
            counts.append(len(parameters))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        await load_pair_history(session, events)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(counts) == 1
    return counts[0]


async def test_the_user_and_problem_lists_are_bound_once(session: AsyncSession) -> None:
    small, large = _events(users=2, problems=1), _events(users=7, problems=5)

    fixed_small = await _bound_parameters(session, small) - (2 + 1)
    fixed_large = await _bound_parameters(session, large) - (7 + 5)

    assert fixed_small == fixed_large
    assert fixed_small <= 2
