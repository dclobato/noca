#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A Web judgment the judge gave up on is visible to staff and recoverable through the rejudge (#365)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, Verdict
from tests.web._web_templates import web_templates
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment
from web.models import Contest, Problem, SubmissionJudgment, SubmissionJudgmentAudit, User
from web.services.judging_service import RejudgeNotEligibleError, get_judging_history, rejudge_submission
from web.services.judgment_utils import is_held_judgment, judgment_operational_state

REASON = "Restored the missing language image."


async def _run(
    session: AsyncSession, problem: Problem, team: User, status: JudgmentStatus, **fields: object
) -> SubmissionJudgment:
    _, judgment = await _make_submission_with_judgment(
        session,
        problem=problem,
        team=team,
        language=await _make_language(session),
        status=status,
        autojudge_verdict=fields.pop("autojudge_verdict", None),  # type: ignore[arg-type]
    )
    for name, value in fields.items():
        setattr(judgment, name, value)
    await session.flush()
    return judgment


@pytest.mark.parametrize(
    ("status", "fields", "expected"),
    [
        (JudgmentStatus.QUEUED, {}, None),
        (JudgmentStatus.JUDGING, {"last_operational_reason": "pool_exhausted"}, "retrying"),
        (JudgmentStatus.DISPATCHED, {"held_at": datetime.now(UTC), "hold_reason": "retry_exhausted"}, "held"),
        (JudgmentStatus.FAILED, {"held_at": datetime.now(UTC)}, "failed"),
        (JudgmentStatus.DONE, {"last_operational_reason": "docker", "autojudge_verdict": Verdict.AC}, None),
    ],
)
async def test_operational_state_reports_failed_held_and_retrying_judgments(
    session: AsyncSession,
    contest_problem: Problem,
    team_user: User,
    status: JudgmentStatus,
    fields: dict[str, object],
    expected: str | None,
) -> None:
    judgment = await _run(session, contest_problem, team_user, status, **fields)
    assert judgment_operational_state(judgment) == expected
    assert judgment_operational_state(None) is None
    assert is_held_judgment(judgment) is (expected == "held")


async def test_a_held_judgment_is_recovered_by_a_linked_successor(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """The held judgment is superseded, evidence kept, and one queued successor with a fresh budget replaces it."""
    held = await _run(
        session,
        contest_problem,
        team_user,
        JudgmentStatus.JUDGING,
        held_at=datetime.now(UTC),
        hold_reason="retry_exhausted",
        operational_attempt_count=4,
        last_operational_reason="pool_exhausted",
    )

    new = await rejudge_submission(
        session, held.submission_id, admin_user, running_contest, reason=REASON, expected_judgment_id=held.id
    )

    assert held.status == JudgmentStatus.SUPERSEDED
    assert (held.hold_reason, held.operational_attempt_count) == ("retry_exhausted", 4)
    assert new.status == JudgmentStatus.QUEUED
    assert (new.operational_attempt_count, new.held_at, new.last_operational_reason) == (0, None, None)


async def test_a_judgment_that_is_merely_retrying_is_not_recoverable_by_hand(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """Until the budget is spent the judge is still working on it, so nobody supersedes it."""
    retrying = await _run(
        session,
        contest_problem,
        team_user,
        JudgmentStatus.JUDGING,
        last_operational_reason="docker",
        operational_attempt_count=1,
    )

    with pytest.raises(RejudgeNotEligibleError):
        await rejudge_submission(
            session,
            retrying.submission_id,
            admin_user,
            running_contest,
            reason=REASON,
            expected_judgment_id=retrying.id,
        )


async def test_the_hold_appears_in_the_staff_history_and_in_the_rendered_partial(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """An ``OPERATIONAL_HOLD`` audit row is neither a status nor a verdict change, yet it must be listed."""
    held = await _run(session, contest_problem, team_user, JudgmentStatus.JUDGING, held_at=datetime.now(UTC))
    session.add(
        SubmissionJudgmentAudit(
            judgment_id=held.id,
            submission_id=held.submission_id,
            event_source="WORKER",
            event_type="OPERATIONAL_HOLD",
            from_status=JudgmentStatus.JUDGING,
            to_status=JudgmentStatus.JUDGING,
            message="Held for an operator: retry_exhausted",
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    submission_id = held.submission_id
    await session.refresh(held, ["audit_logs"])

    history = await get_judging_history(session, submission_id, admin_user, running_contest)

    [entry] = [entry for entry in history.entries if entry.kind == "hold"]
    assert (entry.status, entry.verdict, entry.reason) == (
        JudgmentStatus.JUDGING,
        None,
        "Held for an operator: retry_exhausted",
    )
    html = (
        web_templates()
        .env.get_template("submissions/_judging_history.html")
        .render(
            judging_history=history,
            contest_minutes=lambda value: value // 60,
            judgmentstatus_badge_classes={},
            judgmentstatus_labels={},
            verdict_badge=lambda value: value,
        )
    )
    assert "Held for an operator: retry_exhausted" in html


async def test_a_hold_audit_row_without_a_target_status_is_still_listed(
    session: AsyncSession, running_contest: Contest, admin_user: User, contest_problem: Problem, team_user: User
) -> None:
    """Both skip rules of the history builder must let the hold through, even with no ``to_status``."""
    held = await _run(session, contest_problem, team_user, JudgmentStatus.DISPATCHED, held_at=datetime.now(UTC))
    session.add(
        SubmissionJudgmentAudit(
            judgment_id=held.id,
            submission_id=held.submission_id,
            event_source="WORKER",
            event_type="OPERATIONAL_HOLD",
            message="legacy-shaped hold",
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    submission_id = held.submission_id
    await session.refresh(held, ["audit_logs"])

    history = await get_judging_history(session, submission_id, admin_user, running_contest)

    assert [entry.kind for entry in history.entries if entry.kind == "hold"] == ["hold"]
