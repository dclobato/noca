#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest event writer, pending handle, audit scope and readers (#391)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.contest_event_payloads import ContestEventPayloadError
from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment
from web.models import Contest, ContestEvent, Problem, SubmissionJudgmentAudit, UberAdmin, User
from web.services.contest_event_service import (
    PendingContestEvent,
    actor_label,
    contest_has_started,
    list_contest_events,
    list_public_events,
    list_staff_events,
    record_contest_event,
)


async def _count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(ContestEvent)) or 0)


def test_actor_labels(admin_user: User, uberadmin: UberAdmin) -> None:
    """Contest users, UberAdmins and the system get distinct snapshot labels."""
    assert actor_label(admin_user) == "Admin 1 (admin_1)"
    assert actor_label(uberadmin) == "UberAdmin Test (uberadmin_test) — UberAdmin"
    assert actor_label(None) == "System"


def test_contest_has_started_handles_naive_start(running_contest: Contest) -> None:
    """A naive SQLite start time compares correctly with an aware clock."""
    naive_start = datetime(2026, 1, 1, 12, 0)
    running_contest.start_time = naive_start
    assert contest_has_started(running_contest, datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    assert not contest_has_started(running_contest, datetime(2026, 1, 1, 11, 59, tzinfo=UTC))


async def test_writer_records_time_actor_and_refs(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, contest_problem: Problem
) -> None:
    """The writer snapshots the actor, computes contest time and flushes without committing."""
    event = await record_contest_event(
        session,
        running_contest,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        actor=uberadmin,
        public={"language": "all", "queued_count": 3},
        reason_category=ContestEventReasonCategory.LIMITS,
        reason="  " + "r" * 1200,
        problem_id=contest_problem.id,
    )
    assert event is not None
    assert event.actor_uberadmin_id == uberadmin.id and event.actor_user_id is None
    assert event.visibility == "public" and event.reason_category == "limits"
    assert len(event.reason or "") == 1000
    assert 29 * 60 <= event.timestamp_seconds <= 31 * 60
    assert event.payload == {"public": {"language": "all", "queued_count": 3}, "staff": {"batch_id": None}}
    await session.rollback()
    assert await _count(session) == 0


async def test_writer_skips_before_start_except_the_start(session: AsyncSession, running_contest: Contest) -> None:
    """Nothing is logged before the start, except the early start itself."""
    running_contest.start_time = datetime.now(UTC) + timedelta(hours=1)
    assert (
        await record_contest_event(session, running_contest, ContestEventKind.SCOREBOARD_RELEASED, actor=None) is None
    )
    started = await record_contest_event(
        session,
        running_contest,
        ContestEventKind.CONTEST_STARTED_EARLY,
        actor=None,
        public={"old_start_time": "a", "new_start_time": "b"},
    )
    assert started is not None and started.timestamp_seconds == 0


async def test_writer_refuses_payload_outside_the_schema(session: AsyncSession, running_contest: Contest) -> None:
    """An unknown nested key or a staff part on a public kind is refused, not stored."""
    with pytest.raises(ContestEventPayloadError):
        await record_contest_event(
            session,
            running_contest,
            ContestEventKind.REJUDGE_RECOVERY_BATCH,
            actor=None,
            public={"problems": [{"letter": "A", "title": "T", "team": "leak"}], "recovered_count": 1},
        )
    with pytest.raises(ContestEventPayloadError):
        await record_contest_event(
            session,
            running_contest,
            ContestEventKind.VERDICT_OVERRIDE,
            actor=None,
            public={"original_verdict": "WA"},
            staff={"original_verdict": "WA", "new_verdict": "AC"},
        )
    assert await _count(session) == 0


async def test_settings_visibility_follows_the_public_part(session: AsyncSession, running_contest: Contest) -> None:
    """A settings change is public only when a public field changed."""
    staff_only = await record_contest_event(
        session,
        running_contest,
        ContestEventKind.CONTEST_SETTINGS_CHANGED,
        actor=None,
        staff={"changes": {"tasks_timeout_minutes": {"old": 5, "new": 10}}},
    )
    public = await record_contest_event(
        session,
        running_contest,
        ContestEventKind.CONTEST_SETTINGS_CHANGED,
        actor=None,
        public={"changes": {"duration_minutes": {"old": 120, "new": 150}}},
        staff={"changes": {"tasks_timeout_minutes": {"old": 5, "new": 10}}},
    )
    assert staff_only is not None and staff_only.visibility == "staff"
    assert public is not None and public.visibility == "public"
    projections = await list_public_events(session, running_contest)
    assert [projection.public for projection in projections] == [
        {"changes": {"duration_minutes": {"old": 120, "new": 150}}}
    ]


async def test_pending_event_is_lazy_and_finalized_by_reassignment(
    session: AsyncSession, running_contest: Contest
) -> None:
    """No event without ensure(); finalize replaces the payload and it persists."""
    async with PendingContestEvent(
        session,
        running_contest,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        actor=None,
        public={"language": "all", "queued_count": 0},
    ):
        pass
    assert await _count(session) == 0

    async with PendingContestEvent(
        session,
        running_contest,
        ContestEventKind.REJUDGE_LIMIT_BATCH,
        actor=None,
        public={"language": "all", "queued_count": 0},
    ) as pending:
        first = await pending.ensure()
        assert first is not None and await pending.ensure() is first
        pending.finalize(public={"language": "all", "queued_count": 4})
    await session.commit()
    session.expire_all()
    stored = (await session.scalars(select(ContestEvent))).one()
    assert stored.payload["public"]["queued_count"] == 4


async def test_scope_stamps_model_hook_audits_only_inside_the_action(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    """Transitions flushed inside an open event are linked; later ones are not."""
    _, judgment = await _make_submission_with_judgment(
        session,
        problem=contest_problem,
        team=team_user,
        language=await _make_language(session),
        status=JudgmentStatus.DONE,
        autojudge_verdict=Verdict.WA,
        final_verdict=Verdict.WA,
    )
    async with PendingContestEvent(
        session, running_contest, ContestEventKind.REJUDGE, actor=None, public={}, staff={}
    ) as pending:
        event = await pending.ensure()
        judgment.status = JudgmentStatus.SUPERSEDED
    judgment.error_message = "after the action"
    await session.flush()
    audits = (
        await session.scalars(
            select(SubmissionJudgmentAudit)
            .where(
                SubmissionJudgmentAudit.event_source == "model_hook", SubmissionJudgmentAudit.event_type == "updated"
            )
            .order_by(SubmissionJudgmentAudit.created_at)
        )
    ).all()
    assert event is not None
    assert [audit.contest_event_id for audit in audits] == [event.id, None]
    assert "noca.contest_event_id" not in session.info


async def test_readers_split_staff_and_public(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    """Staff sees every row; the public sees a projection without teams, staff parts or staff reasons."""
    await record_contest_event(
        session,
        running_contest,
        ContestEventKind.VERDICT_OVERRIDE,
        actor=None,
        staff={"original_verdict": "WA", "new_verdict": "AC"},
        reason="Team A was right",
        team_id=team_user.id,
        problem_id=contest_problem.id,
    )
    await record_contest_event(
        session,
        running_contest,
        ContestEventKind.REJUDGE,
        actor=None,
        staff={"from_verdict": "WA"},
        reason="Team A asked",
        reason_category=ContestEventReasonCategory.OTHER,
        team_id=team_user.id,
        problem_id=contest_problem.id,
    )
    staff = await list_staff_events(session, running_contest)
    assert [event.kind for event in staff] == ["VERDICT_OVERRIDE", "REJUDGE"]
    (public,) = await list_public_events(session, running_contest)
    assert public.kind is ContestEventKind.REJUDGE
    assert public.reason is None and public.reason_category == "other"
    assert public.problem_letter == "A" and public.public == {"submission_count": 1}
    assert not hasattr(public, "team_id")
    assert await list_staff_events(session, running_contest, kinds=[ContestEventKind.REJUDGE]) == staff[1:]
    assert await list_staff_events(session, running_contest, problem_id="other") == []


async def test_public_reader_drops_forged_rows(session: AsyncSession, running_contest: Contest) -> None:
    """A stored staff kind tagged public, or a public part outside the schema, never reaches the public."""
    session.add_all(
        [
            ContestEvent(
                contest_id=running_contest.id,
                kind="VERDICT_OVERRIDE",
                timestamp_seconds=1,
                actor_label="Judge",
                visibility="public",
                payload={"public": {}, "staff": {}},
            ),
            ContestEvent(
                contest_id=running_contest.id,
                kind="REJUDGE",
                timestamp_seconds=2,
                actor_label="Judge",
                visibility="public",
                payload={"public": {"submission_count": 1, "team": "leak"}, "staff": {}},
            ),
            ContestEvent(
                contest_id=running_contest.id,
                kind="CONTEST_SETTINGS_CHANGED",
                timestamp_seconds=3,
                actor_label="Admin",
                visibility="public",
                payload={
                    "public": {"changes": {}},
                    "staff": {"changes": {"tasks_timeout_minutes": {"old": 1, "new": 2}}},
                },
            ),
        ]
    )
    await session.flush()
    assert await list_public_events(session, running_contest) == []
    assert len(await list_staff_events(session, running_contest)) == 3


async def test_unknown_audience_fails_closed(session: AsyncSession, running_contest: Contest) -> None:
    """Only "staff" and "public" are accepted."""
    with pytest.raises(ValueError, match="audience"):
        await list_contest_events(session, running_contest, audience="team")  # type: ignore[arg-type]
