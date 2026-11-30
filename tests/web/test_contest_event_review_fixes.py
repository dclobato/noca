#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regression tests for the code-review findings on the contest event log (#391, C3–C11, C14)."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_event_payloads import ContestEventPayloadError, normalize_payload
from shared.contest_events import ContestEventKind, ContestEventVisibility
from shared.enumerations import RoleEnum
from tests.web.test_contest_service import _make_language
from web.models import Contest, ContestEvent, Language, Problem, ProblemLanguageLimit, UberAdmin, User
from web.services.contest_event_service import list_public_events, list_staff_events
from web.services.contest_event_service.report import build_event_rows, summarize
from web.services.contest_user_service import create_user, update_user
from web.services.problem_service import limit_changes
from web.services.problem_service.limit_changes import apply_fallback_limit_change


async def _events(session: AsyncSession) -> list[ContestEvent]:
    return list((await session.scalars(select(ContestEvent).order_by(ContestEvent.created_at))).all())


async def test_c3_user_creation_rechecks_the_end_under_the_lock(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """A contest that ended while the request waited refuses the new user and writes no event."""
    await session.commit()
    await session.execute(update(Contest).where(Contest.id == running_contest.id).values(duration_minutes=1))
    with pytest.raises(HTTPException) as caught:
        await create_user(
            session,
            running_contest,
            uberadmin,
            username="too_late",
            fullname="Too Late",
            role=RoleEnum.JUDGE,
            password="TestPass1!",
        )
    assert caught.value.status_code == 403
    assert await _events(session) == []


async def test_c4_profile_edit_keeps_the_locked_row_role_and_team_only_policy(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, judge_user: User
) -> None:
    """role=None keeps the committed role; the team-only session policy is ignored for a judge."""
    running_contest.chief_judge_id = judge_user.id
    await session.commit()
    before_policy = judge_user.allow_concurrent_login
    await update_user(
        session,
        running_contest,
        judge_user,
        actor=uberadmin,
        fullname="Judge Renamed",
        role=None,
        allow_concurrent_login=not before_policy,
        session_policy_for_teams_only=True,
    )
    assert judge_user.role is RoleEnum.JUDGE and judge_user.allow_concurrent_login == before_policy
    (event,) = await _events(session)
    assert set(event.payload["staff"]["changes"]) == {"fullname"}


async def _language_and_override(session: AsyncSession, problem: Problem, **values: int | None) -> str:
    language = await _make_language(session, "python3", "Python 3")
    session.add(
        ProblemLanguageLimit(
            problem_id=problem.id,
            language_id=language.id,
            time_limit_ms=values.get("time_limit_ms", 2000),
            memory_limit_kb=values.get("memory_limit_kb", problem.memory_limit_kb),
            pids_limit=values.get("pids_limit", problem.pids_limit),
            output_limit_in_bytes=values.get("output_limit_in_bytes"),
            repetitions=1,
        )
    )
    await session.flush()
    return language.id


async def test_c5_a_concurrent_override_change_is_not_attributed_to_the_fallback_save(
    session: AsyncSession,
    running_contest: Contest,
    admin_user: User,
    contest_problem: Problem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An override rewritten during the save (as a late profiling result would) stays out of the event."""
    language_id = await _language_and_override(session, contest_problem)
    original = limit_changes.apply_fallback_limits

    async def apply_and_meddle(inner_session: AsyncSession, problem: Problem) -> bool:
        await inner_session.execute(
            update(ProblemLanguageLimit).where(ProblemLanguageLimit.problem_id == problem.id).values(repetitions=5)
        )
        return await original(inner_session, problem)

    monkeypatch.setattr(limit_changes, "apply_fallback_limits", apply_and_meddle)
    languages = [await session.get(Language, language_id)]
    await apply_fallback_limit_change(session, running_contest, contest_problem, admin_user, languages=languages)
    (event,) = await _events(session)
    assert event.payload["public"]["overrides"] == {}
    assert "time_limit_ms" in event.payload["public"]["fallback"]


async def test_c6_a_language_inheriting_the_output_limit_counts_as_changed(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem
) -> None:
    """A NULL output override inherits the fallback, so a new fallback output limit changes it."""

    inheriting = await _language_and_override(session, contest_problem, output_limit_in_bytes=None)
    other = Language(
        id="cpp",
        name="C++",
        icon="cpp",
        compile_image="c",
        run_image="r",
        compile_cmd=["true"],
        run_cmd=["true"],
        source_filename="main.cpp",
        artifact_path="/sandbox/main",
        artifact_is_source=False,
        compile_timeout_s=10.0,
        active=True,
    )
    session.add(other)
    session.add(
        ProblemLanguageLimit(
            problem_id=contest_problem.id,
            language_id="cpp",
            time_limit_ms=2000,
            memory_limit_kb=contest_problem.memory_limit_kb,
            pids_limit=contest_problem.pids_limit,
            output_limit_in_bytes=contest_problem.output_limit_in_bytes * 2,
            repetitions=1,
        )
    )
    await session.flush()
    languages = [await session.get(Language, inheriting), other]
    await apply_fallback_limit_change(session, running_contest, contest_problem, admin_user, languages=languages)
    (event,) = await _events(session)
    assert inheriting in event.payload["public"]["effective_languages"]


@pytest.mark.parametrize(
    "fallback",
    [
        {"email": {"old": "a@example.com", "new": "b@example.com"}},
        {"time_limit_ms": {"old": "1000", "new": "secret text"}},
    ],
)
def test_c7_public_limit_fallback_accepts_only_numeric_limit_columns(fallback: dict) -> None:
    with pytest.raises(ContestEventPayloadError):
        normalize_payload(
            ContestEventKind.LIMITS_CHANGED,
            ContestEventVisibility.PUBLIC,
            {"public": {"fallback": fallback}, "staff": {}},
        )


@pytest.mark.parametrize("part", [[], "", 0])
def test_c8_non_object_payload_parts_are_refused(part: object) -> None:
    with pytest.raises(ContestEventPayloadError, match="must be objects"):
        normalize_payload(
            ContestEventKind.SCOREBOARD_RELEASED, ContestEventVisibility.PUBLIC, {"public": part, "staff": {}}
        )


async def test_c11_a_malformed_stored_event_does_not_break_the_readers(
    session: AsyncSession, running_contest: Contest
) -> None:
    session.add_all(
        [
            ContestEvent(
                contest_id=running_contest.id,
                kind="SCOREBOARD_RELEASED",
                timestamp_seconds=1,
                actor_label="System",
                visibility="public",
                payload=[1],
            ),
            ContestEvent(
                contest_id=running_contest.id,
                kind="REJUDGE_RECOVERY_BATCH",
                timestamp_seconds=2,
                actor_label="System",
                visibility="public",
                payload={"public": {"problems": [], "recovered_count": 1}, "staff": ["not", "an", "object"]},
            ),
            ContestEvent(
                contest_id=running_contest.id,
                kind="PROBLEM_SET_RELEASED",
                timestamp_seconds=3,
                actor_label="System",
                visibility="public",
                payload={"public": {}, "staff": {}},
            ),
        ]
    )
    await session.flush()
    public = await list_public_events(session, running_contest)
    assert [event.kind for event in public] == [
        ContestEventKind.REJUDGE_RECOVERY_BATCH,
        ContestEventKind.PROBLEM_SET_RELEASED,
    ]
    assert len(await list_staff_events(session, running_contest, problem_id="any")) == 0
    rows = await build_event_rows(session, running_contest)
    assert [row.summary for row in rows][0] == ""


def test_c14_limit_summary_shows_the_values() -> None:
    summary = summarize(
        ContestEventKind.LIMITS_CHANGED,
        {
            "public": {
                "fallback": {},
                "overrides": {
                    "python3": {
                        "change": "changed",
                        "old": {"time_limit_ms": 1000, "memory_limit_kb": 1},
                        "new": {"time_limit_ms": 2000, "memory_limit_kb": 1},
                    }
                },
                "affected": True,
            },
            "staff": {},
        },
    )
    assert "python3 override changed (time_limit_ms: 1000 → 2000)" in summary
