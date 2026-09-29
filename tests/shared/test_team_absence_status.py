#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The one definition of "this team never showed up", shared by every board."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.team_absence_status import load_absent_teams, load_teams_without_activity
from web.models.clarification import Clarification
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem
from web.models.submission import Submission
from web.models.users import Login_History, User


def _sign_in(session: AsyncSession, user: User, when: object) -> None:
    """Record one successful sign-in for *user* at *when*."""
    session.add(Login_History(user_id=user.id, dta_login=when))


async def _submit(session: AsyncSession, user: User, problem: Problem, when: datetime) -> None:
    """Record one submission by *user* at *when*, creating its language on first use."""
    if await session.get(Language, "python3") is None:
        session.add(
            Language(
                id="python3",
                name="Python 3",
                icon="python",
                compile_image="noca/test:compile",
                run_image="noca/test:run",
                compile_cmd=["python3", "-m", "py_compile", "/sandbox/main.py"],
                run_cmd=["python3", "-u", "/sandbox/main.py"],
                source_filename="main.py",
                artifact_path="/sandbox/main.py",
                artifact_is_source=True,
                compile_timeout_s=10.0,
                active=True,
            )
        )
        await session.flush()
    code = "print(1)"
    session.add(
        Submission(
            problem_id=problem.id,
            team_id=user.id,
            language_id="python3",
            source_code=code,
            source_hash=hashlib.sha256(code.encode()).hexdigest(),
            source_size_bytes=len(code),
            timestamp_seconds=60,
            created_at=when,
        )
    )


def _ask(session: AsyncSession, user: User, problem: Problem, when: datetime) -> None:
    """Record one clarification request by *user* at *when*."""
    session.add(
        Clarification(
            team_id=user.id,
            problem_id=problem.id,
            question="Is the input sorted?",
            created_at=when,
            created_timestamp_seconds=60,
        )
    )


@pytest.mark.asyncio
async def test_a_team_with_no_sign_in_is_reported_absent(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    another_team_user: User,
) -> None:
    """Only the team that never signed in comes back."""
    _sign_in(session, team_user, running_contest.start_time + timedelta(minutes=5))
    await session.flush()

    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset({another_team_user.id})


@pytest.mark.asyncio
async def test_a_sign_in_before_the_start_does_not_count(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """Warm-up presence is not presence.

    A team that opened the practice page before the contest opened and then
    walked away is exactly the no-show the marker exists for, so the window
    starts at the contest's own start instant.
    """
    _sign_in(session, team_user, running_contest.start_time - timedelta(minutes=10))
    await session.flush()

    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset({team_user.id})


@pytest.mark.asyncio
async def test_a_submission_since_the_start_counts_as_activity(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """The #270 report: signed in during warm-up, competed on that session, called a no-show.

    The single-session policy keeps the warm-up session alive through the
    start, so a team can submit all contest long without ever signing in
    again. Its submissions are the durable proof the seat was occupied.
    """
    _sign_in(session, team_user, running_contest.start_time - timedelta(minutes=17))
    await _submit(session, team_user, contest_problem, running_contest.start_time + timedelta(minutes=49))
    await session.flush()

    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset()


@pytest.mark.asyncio
async def test_a_clarification_since_the_start_counts_as_activity(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """Asking a question is as much a sign of life as submitting."""
    _ask(session, team_user, contest_problem, running_contest.start_time + timedelta(minutes=3))
    await session.flush()

    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset()


@pytest.mark.asyncio
async def test_activity_before_the_start_does_not_count(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
) -> None:
    """A warm-up submission or question is still warm-up: the window opens at the start."""
    await _submit(session, team_user, contest_problem, running_contest.start_time - timedelta(minutes=10))
    _ask(session, team_user, contest_problem, running_contest.start_time - timedelta(minutes=8))
    await session.flush()

    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset({team_user.id})


@pytest.mark.asyncio
async def test_only_teams_are_considered(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
    judge_user: User,
) -> None:
    """Staff accounts are not on the board and are never reported."""
    absent = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent == frozenset({team_user.id})
    assert judge_user.id not in absent


@pytest.mark.asyncio
async def test_another_contest_is_not_reported(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    team_user: User,
) -> None:
    """The lookup is scoped to the contest asked about."""
    absent = await load_teams_without_activity(session, stopped_contest.id, since=stopped_contest.start_time)

    assert absent == frozenset()
    assert team_user.id not in absent


# ---------------------------------------------------------------------------
# The presence half (#219)
# ---------------------------------------------------------------------------


class _FakePresence:
    """A Valkey stand-in whose live keys are exactly the ids it was given."""

    def __init__(self, online_ids: set[str], *, fail: bool = False) -> None:
        self._online = online_ids
        self._fail = fail
        self.requested: list[str] = []

    async def mget(self, keys: list[str]) -> list[str | None]:
        if self._fail:
            raise RuntimeError("valkey is unreachable")
        self.requested = list(keys)
        return ["1" if any(key.endswith(f":{user_id}") for user_id in self._online) else None for key in keys]


@pytest.mark.asyncio
async def test_a_team_present_since_before_the_start_is_not_absent(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """The #219 report: logged in during warm-up, working, marked as a no-show.

    `Start contest now` moves the start to the present instant, so the team's
    warm-up sign-in falls outside the window. Only presence can tell that seat
    apart from an empty one.
    """
    _sign_in(session, team_user, running_contest.start_time - timedelta(minutes=5))
    await session.flush()

    without_presence = await load_absent_teams(session, running_contest.id, since=running_contest.start_time)
    with_presence = await load_absent_teams(
        session,
        running_contest.id,
        since=running_contest.start_time,
        valkey=_FakePresence({team_user.id}),
    )

    assert team_user.id in without_presence, "the sign-in window alone still reports the bug"
    assert with_presence == frozenset(), "presence clears it"


@pytest.mark.asyncio
async def test_a_team_that_walked_away_after_warm_up_is_still_absent(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """The case the window exists for, and the reason it is kept beside presence.

    Dropping the window instead of adding presence would have traded the false
    positive above for this false negative, which is the one the feature was
    built to catch.
    """
    _sign_in(session, team_user, running_contest.start_time - timedelta(minutes=5))
    await session.flush()

    absent = await load_absent_teams(
        session,
        running_contest.id,
        since=running_contest.start_time,
        valkey=_FakePresence(set()),
    )

    assert absent == frozenset({team_user.id})


@pytest.mark.asyncio
async def test_presence_never_adds_a_team_to_the_answer(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """A team that signed in since the start is never asked about, let alone marked."""
    _sign_in(session, team_user, running_contest.start_time + timedelta(minutes=1))
    await session.flush()
    presence = _FakePresence(set())

    absent = await load_absent_teams(session, running_contest.id, since=running_contest.start_time, valkey=presence)

    assert absent == frozenset()
    assert presence.requested == [], "no round trip for a team the window already cleared"


@pytest.mark.asyncio
async def test_a_valkey_outage_falls_back_to_the_sign_in_window(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """The failure direction is deliberate: today's behaviour, not a screen of alarms."""
    _sign_in(session, team_user, running_contest.start_time - timedelta(minutes=5))
    await session.flush()

    absent = await load_absent_teams(
        session,
        running_contest.id,
        since=running_contest.start_time,
        valkey=_FakePresence({team_user.id}, fail=True),
    )

    assert absent == frozenset({team_user.id})


@pytest.mark.asyncio
async def test_omitting_valkey_leaves_the_window_alone(
    session: AsyncSession,
    running_contest: Contest,
    team_user: User,
) -> None:
    """A deployment with presence disabled behaves exactly as it did before."""
    absent_without = await load_absent_teams(session, running_contest.id, since=running_contest.start_time)
    absent_legacy = await load_teams_without_activity(session, running_contest.id, since=running_contest.start_time)

    assert absent_without == absent_legacy == frozenset({team_user.id})
