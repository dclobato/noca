#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest events written by user, chief-judge, timing, settings and limit changes (#391)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_languages as contest_languages_table
from shared.enumerations import RoleEnum
from tests.web._contest_admin_test_support import admin_on
from tests.web.test_contest_admin_scoreboard_release import _post
from tests.web.test_contest_service import _make_language, _metadata_input
from web.models import Contest, ContestEvent, Problem, ProblemLanguageLimit, UberAdmin, User
from web.routes.contest_admin_helpers import _end_contest_now
from web.services.contest_service import update_contest_metadata
from web.services.contest_service.lifecycle_events import record_ended_early, record_started_early, settings_snapshot
from web.services.contest_user_service import batch_import_users, create_user, update_user
from web.services.judging_service import set_chief_judge
from web.services.problem_service.limit_changes import apply_fallback_limit_change, apply_limits_tab_change
from web.services.site_service import create_site


async def _events(session: AsyncSession, kind: str | None = None) -> list[ContestEvent]:
    query = select(ContestEvent).order_by(ContestEvent.created_at)
    if kind is not None:
        query = query.where(ContestEvent.kind == kind)
    return list((await session.scalars(query)).all())


async def test_user_added_after_the_start_names_the_user_and_the_chief_judge_change(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """The first judge added is promoted to chief judge; the event records both."""
    judge, _ = await create_user(
        session,
        running_contest,
        uberadmin,
        username="late_judge",
        fullname="Late Judge",
        role=RoleEnum.JUDGE,
        password="TestPass1!",
    )
    (event,) = await _events(session)
    assert event.kind == "USER_ADDED" and event.visibility == "staff" and event.team_id is None
    assert event.payload["staff"]["subject"] == {
        "username": "late_judge",
        "fullname": "Late Judge",
        "role": "JUDGE",
        "site": None,
    }
    assert event.payload["staff"]["chief_judge"] == {"old": None, "new": "Late Judge (late_judge)"}
    assert event.actor_uberadmin_id == uberadmin.id and running_contest.chief_judge_id == judge.id


async def test_team_added_references_the_team(session: AsyncSession, running_contest: Contest, uberadmin) -> None:
    site = await create_site(session, running_contest, "Main")
    await session.flush()
    team, _ = await create_user(
        session,
        running_contest,
        uberadmin,
        username="late_team",
        fullname="Late Team",
        role=RoleEnum.TEAM,
        password="TestPass1!",
        site_id=site.id,
    )
    (event,) = await _events(session)
    assert event.team_id == team.id and event.payload["staff"]["subject"]["site"] == "Main"


async def test_no_user_event_before_the_start(session: AsyncSession, running_contest: Contest, uberadmin) -> None:
    running_contest.start_time = datetime.now(UTC) + timedelta(days=1)
    await create_user(
        session,
        running_contest,
        uberadmin,
        username="early",
        fullname="Early",
        role=RoleEnum.JUDGE,
        password="TestPass1!",
    )
    assert await _events(session) == []


async def test_user_update_records_changes_but_never_credential_values(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, judge_user: User
) -> None:
    """A password/email edit names the judge and records only the fact of the change."""
    await session.commit()
    await update_user(
        session,
        running_contest,
        judge_user,
        actor=uberadmin,
        fullname=judge_user.fullname,
        role=RoleEnum.JUDGE,
        password="Secret-Pass-9",
        email="judge.secret@example.com",
    )
    (event,) = await _events(session)
    staff = event.payload["staff"]
    assert event.kind == "USER_UPDATED" and staff["subject"]["username"] == "judge_x"
    assert staff["changes"] == {} and sorted(staff["credentials_changed"]) == ["email", "password"]
    serialized = json.dumps(event.payload)
    assert "judge.secret" not in serialized and "Secret-Pass" not in serialized


async def test_noop_user_update_writes_nothing(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, judge_user: User
) -> None:
    running_contest.chief_judge_id = judge_user.id  # already reconciled, so the edit changes nothing
    await session.commit()
    await update_user(
        session, running_contest, judge_user, actor=uberadmin, fullname=judge_user.fullname, role=RoleEnum.JUDGE
    )
    assert await _events(session) == []


async def test_profile_rename_records_old_and_new(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, judge_user: User
) -> None:
    await session.commit()
    await update_user(session, running_contest, judge_user, actor=uberadmin, fullname="Judge Z", role=RoleEnum.JUDGE)
    (event,) = await _events(session)
    assert event.payload["staff"]["changes"] == {"fullname": {"old": "Judge X", "new": "Judge Z"}}


async def test_batch_import_writes_one_event_per_committed_row(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """Each created row is its own action; a failing row writes nothing."""
    result = await batch_import_users(
        session,
        running_contest,
        uberadmin,
        [
            {"username": "b_one", "role": "judge", "fullname": "B One"},
            {"username": "b_two", "role": "judge", "fullname": "B Two"},
            {"username": "bad name!", "role": "judge", "fullname": "Bad"},
        ],
    )
    assert (result.created, result.failed) == (2, 1)
    events = await _events(session, "USER_ADDED")
    assert [event.payload["staff"]["subject"]["username"] for event in events] == ["b_one", "b_two"]


async def test_chief_judge_assignment_writes_only_on_a_change(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    judge_user: User,
    another_judge_user: User,
) -> None:
    running_contest.chief_judge_id = judge_user.id
    await session.flush()
    await set_chief_judge(session, running_contest, judge_user.id, uberadmin)
    assert await _events(session) == []
    await set_chief_judge(session, running_contest, another_judge_user.id, uberadmin)
    (event,) = await _events(session)
    assert event.kind == "CHIEF_JUDGE_CHANGED" and event.visibility == "staff"
    assert event.payload["staff"] == {"old": "Judge X (judge_x)", "new": "Judge Y (judge_y)"}


async def test_end_now_records_the_full_timing_diff_once(
    session: AsyncSession, running_contest: Contest, admin_user: User
) -> None:
    """Public timing changes and staff timeouts are split; a same-minute repeat writes nothing."""
    before = settings_snapshot(running_contest)
    _end_contest_now(running_contest, now=datetime.now(UTC))
    event = await record_ended_early(session, running_contest, admin_user, before)
    assert event is not None and event.visibility == "public"
    public, staff = event.payload["public"]["changes"], event.payload["staff"]["changes"]
    assert set(public) == {"duration_minutes", "stop_answers_after", "stop_updating_scoreboard"}
    assert public["duration_minutes"]["old"] == 120 and public["duration_minutes"]["new"] < 120
    assert set(staff) <= {"clarifications_timeout_minutes", "tasks_timeout_minutes", "review_timeout_minutes"}

    repeat_before = settings_snapshot(running_contest)
    _end_contest_now(running_contest, now=datetime.now(UTC))
    assert await record_ended_early(session, running_contest, admin_user, repeat_before) is None


async def test_start_now_is_recorded_at_contest_time_zero(
    session: AsyncSession, running_contest: Contest, admin_user: User
) -> None:
    old_start = datetime.now(UTC) + timedelta(hours=2)
    running_contest.start_time = datetime.now(UTC)
    event = await record_started_early(session, running_contest, admin_user, old_start)
    assert event is not None and event.timestamp_seconds == 0
    assert event.payload["public"]["old_start_time"] == old_start.isoformat()


async def test_metadata_save_splits_public_and_staff_fields(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """A longer contest is public; the new site stays in the staff part and the projection hides it."""
    python = await _make_language(session, "python3", "Python 3")
    running_contest.contest_timezone = "UTC"
    await session.execute(
        insert(contest_languages_table), [{"contest_id": running_contest.id, "language_id": python.id}]
    )
    await session.commit()
    metadata = _metadata_input(
        start_time=running_contest.local_start_time.strftime("%Y-%m-%dT%H:%M"),
        duration_minutes=150,
        stop_answers_after=running_contest.stop_answers_after,
        stop_updating_scoreboard=running_contest.stop_updating_scoreboard,
        clarifications_timeout_minutes=running_contest.clarifications_timeout_minutes,
        tasks_timeout_minutes=running_contest.tasks_timeout_minutes,
        review_timeout_minutes=running_contest.review_timeout_minutes,
        allow_print_requests=running_contest.allow_print_requests,
        release_problem_set_after_end=running_contest.release_problem_set_after_end,
    )
    result = await update_contest_metadata(
        session, running_contest, uberadmin, metadata=metadata, site_names=["Main"], language_ids=[python.id]
    )
    assert result.success, result.errors
    (event,) = await _events(session)
    assert event.kind == "CONTEST_SETTINGS_CHANGED" and event.visibility == "public"
    assert event.payload["public"]["changes"] == {"duration_minutes": {"old": 120, "new": 150}}
    assert event.payload["staff"]["sites"] == {"old": [], "new": ["Main"]}


async def _limits_setup(session: AsyncSession, problem: Problem) -> list:
    language = await _make_language(session, "python3", "Python 3")
    await session.flush()
    return [language]


async def test_fallback_change_with_every_language_overridden_is_recorded(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem
) -> None:
    """The effective limits do not change and no batch exists, yet the stored change is logged."""
    languages = await _limits_setup(session, contest_problem)
    session.add(
        ProblemLanguageLimit(
            problem_id=contest_problem.id,
            language_id=languages[0].id,
            time_limit_ms=3000,
            memory_limit_kb=contest_problem.memory_limit_kb,
            pids_limit=contest_problem.pids_limit,
            output_limit_in_bytes=None,
            repetitions=1,
        )
    )
    await session.flush()
    change = await apply_fallback_limit_change(
        session, running_contest, contest_problem, admin_user, languages=languages
    )
    assert change.applied and change.batch is None
    (event,) = await _events(session)
    assert event.kind == "LIMITS_CHANGED" and event.reason_category == "limits"
    public = event.payload["public"]
    assert public["fallback"]["time_limit_ms"] == {"old": 1000, "new": 3000}
    assert public["effective_languages"] == [] and public["affected"] is False


async def test_override_equal_to_the_inherited_value_is_recorded(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem
) -> None:
    """An inherited output limit made explicit at the same value changes storage, not the effective limit."""
    languages = await _limits_setup(session, contest_problem)
    language = languages[0]
    session.add(
        ProblemLanguageLimit(
            problem_id=contest_problem.id,
            language_id=language.id,
            time_limit_ms=2000,
            memory_limit_kb=contest_problem.memory_limit_kb,
            pids_limit=contest_problem.pids_limit,
            output_limit_in_bytes=None,
            repetitions=1,
        )
    )
    await session.flush()
    form = {
        f"lang_time_{language.id}": "2000",
        f"lang_mem_{language.id}": str(contest_problem.memory_limit_kb),
        f"lang_pids_{language.id}": str(contest_problem.pids_limit),
        f"lang_out_{language.id}": str(contest_problem.output_limit_in_bytes),
    }
    batch = await apply_limits_tab_change(
        session, running_contest, contest_problem, admin_user, languages=languages, form=form
    )
    (event,) = await _events(session)
    assert batch is None
    override = event.payload["public"]["overrides"][language.id]
    assert override["change"] == "changed"
    assert override["old"]["output_limit_in_bytes"] is None
    assert override["new"]["output_limit_in_bytes"] == contest_problem.output_limit_in_bytes
    assert event.payload["public"]["effective_languages"] == []


async def test_identical_limits_save_writes_nothing(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem
) -> None:
    languages = await _limits_setup(session, contest_problem)
    await apply_limits_tab_change(session, running_contest, contest_problem, admin_user, languages=languages, form={})
    assert await _events(session) == []


async def test_scoreboard_release_writes_one_event_and_a_repeat_writes_none(
    session: AsyncSession, stopped_contest: Contest, uberadmin: UberAdmin
) -> None:
    """The release decides on the locked row, so a second request is a no-op without an event."""

    admin = await admin_on(session, stopped_contest, uberadmin, "admin_ev")
    await _post(session, stopped_contest, admin)
    await _post(session, stopped_contest, admin)
    (event,) = await _events(session)
    assert event.kind == "SCOREBOARD_RELEASED" and event.visibility == "public"
    assert event.actor_user_id == admin.id
