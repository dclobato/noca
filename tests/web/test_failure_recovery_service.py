#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Failure selection and batch recovery of failed and held Web judgments (#366)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import JudgmentStatus, Verdict
from tests.web.test_judging_service import _make_language, _make_submission_with_judgment
from web.models import (
    Contest,
    JudgmentRecoveryBatch,
    JudgmentRecoveryBatchItem,
    Language,
    Problem,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    User,
)
from web.services.judging_service import rejudge_submission
from web.services.judging_service.failure_recovery_confirm import confirm_recovery_batch
from web.services.judging_service.failure_recovery_prepare import (
    PREPARED_BATCH_TTL,
    cancel_recovery_batch,
    prepare_recovery_batch,
    prune_abandoned_batches,
)
from web.services.judging_service.failure_selection import FailureFilters, count_interventions

REASON = "Fixed the missing test assets."
NOW = datetime.now(UTC)


async def _failed(
    session: AsyncSession, problem: Problem, team: User, language: Language, *, at: datetime | None = None
) -> tuple[Submission, SubmissionJudgment]:
    return await _make_submission_with_judgment(
        session, problem=problem, team=team, language=language, status=JudgmentStatus.FAILED, created_at=at
    )


async def _held(
    session: AsyncSession, problem: Problem, team: User, language: Language
) -> tuple[Submission, SubmissionJudgment]:
    submission, judgment = await _make_submission_with_judgment(
        session, problem=problem, team=team, language=language, status=JudgmentStatus.QUEUED
    )
    judgment.held_at = NOW
    judgment.hold_reason = "retry_exhausted"
    await session.flush()
    return submission, judgment


async def _settle_verdict(session: AsyncSession, judgment: SubmissionJudgment, verdict: Verdict) -> None:
    await session.execute(
        update(SubmissionJudgment).where(SubmissionJudgment.id == judgment.id).values(final_verdict=verdict)
    )
    await session.refresh(judgment)


async def test_count_uses_the_current_judgment_not_a_historical_failure(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    """A failure that was recovered, a queued retry and a finished judgment are not interventions."""
    language = await _make_language(session)
    await _failed(session, contest_problem, team_user, language)
    await _held(session, contest_problem, team_user, language)
    recovered, old = await _failed(session, contest_problem, team_user, language)
    old.status = JudgmentStatus.SUPERSEDED
    session.add(
        SubmissionJudgment(submission_id=recovered.id, status=JudgmentStatus.QUEUED, created_at=NOW + timedelta(1))
    )
    await _make_submission_with_judgment(
        session, problem=contest_problem, team=team_user, language=language, status=JudgmentStatus.JUDGING
    )
    await session.flush()

    counts = await count_interventions(session, running_contest)

    assert (counts.failed, counts.held, counts.total) == (1, 1, 2)


async def test_count_is_isolated_between_contests(
    session: AsyncSession, running_contest: Contest, stopped_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    assert (await count_interventions(session, stopped_contest)).total == 0


async def test_filters_combine_problem_language_and_condition(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User
) -> None:
    py = await _make_language(session)
    cpp = await _make_language(session, "cpp", "C++")
    await _failed(session, contest_problem, team_user, py)
    await _failed(session, contest_problem, team_user, cpp)
    await _held(session, contest_problem, team_user, cpp)

    only_cpp = await count_interventions(session, running_contest, FailureFilters(language_id="cpp"))
    only_held = await count_interventions(session, running_contest, FailureFilters(condition="HELD"))
    both = await count_interventions(session, running_contest, FailureFilters(language_id="cpp", condition="FAILED"))

    assert (only_cpp.total, only_held.held, both.total) == (2, 1, 1)


async def test_prepare_all_filtered_fixes_the_set_and_ignores_later_failures(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    for _ in range(3):
        await _failed(session, contest_problem, team_user, language)
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    late, _ = await _failed(session, contest_problem, team_user, language)

    outcome = await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)

    assert (batch.selected_count, batch.recovered_count, batch.skipped_count) == (3, 3, 0)
    assert len(outcome.successors) == 3 and late.id not in {s.submission_id for s in outcome.successors}
    assert (await count_interventions(session, running_contest)).failed == 1


async def test_prepare_rows_never_widens_beyond_current_interventions(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    failed, _ = await _failed(session, contest_problem, team_user, language)
    healthy, _ = await _make_submission_with_judgment(
        session, problem=contest_problem, team=team_user, language=language, status=JudgmentStatus.JUDGING
    )
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=[failed.id, healthy.id, "x"]
    )
    items = (await session.scalars(select(JudgmentRecoveryBatchItem))).all()
    assert [i.submission_id for i in items] == [failed.id] and batch.selected_count == 1


async def test_empty_selection_is_rejected(session: AsyncSession, running_contest: Contest, admin_user: User) -> None:
    with pytest.raises(HTTPException) as caught:
        await prepare_recovery_batch(
            session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
        )
    assert caught.value.status_code == 400


async def test_confirm_skips_items_recovered_individually_or_no_longer_eligible(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    recovered, recovered_origin = await _failed(session, contest_problem, team_user, language)
    finished, finished_origin = await _failed(session, contest_problem, team_user, language)
    changed, _ = await _failed(session, contest_problem, team_user, language)
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    # Recovered by the individual path before the confirmation.
    await rejudge_submission(
        session, recovered.id, admin_user, running_contest, reason=REASON, expected_judgment_id=recovered_origin.id
    )
    # A result lands for another: it was recovered, judged and finished with a verdict.
    await rejudge_submission(
        session, finished.id, admin_user, running_contest, reason=REASON, expected_judgment_id=finished_origin.id
    )
    successor = await session.scalar(
        select(SubmissionJudgment).where(
            SubmissionJudgment.submission_id == finished.id, SubmissionJudgment.status == JudgmentStatus.QUEUED
        )
    )
    successor.status = JudgmentStatus.DONE
    successor.autojudge_verdict = Verdict.AC
    await session.flush()
    await _settle_verdict(session, successor, Verdict.AC)
    # The third stops being FAILED without being replaced.
    changed_judgment = await session.scalar(
        select(SubmissionJudgment).where(SubmissionJudgment.submission_id == changed.id)
    )
    changed_judgment.status = JudgmentStatus.QUEUED
    await session.flush()

    outcome = await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)

    reasons = {i.submission_id: i.skip_reason for i in batch.items}
    assert outcome.successors == [] and batch.recovered_count == 0 and batch.skipped_count == 3
    assert reasons == {
        recovered.id: "already_recovered",
        finished.id: "already_recovered",
        changed.id: "no_longer_eligible",
    }
    assert batch.recovered_count + batch.skipped_count == batch.selected_count


async def test_confirm_records_audit_and_keeps_submission_time(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    submission, origin = await _failed(session, contest_problem, team_user, language)
    held, held_origin = await _held(session, contest_problem, team_user, language)
    stamp = submission.timestamp_seconds
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )

    outcome = await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=f"  {REASON}  ")

    assert len(outcome.successors) == 2 and batch.status == "COMPLETED" and batch.reason == REASON
    assert submission.timestamp_seconds == stamp
    assert {origin.status, held_origin.status} == {JudgmentStatus.SUPERSEDED}
    audits = (
        await session.scalars(
            select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
        )
    ).all()
    assert {(a.request_origin, a.recovery_batch_id, a.actor_user_id, a.message) for a in audits} == {
        ("failure_recovery_batch", batch.id, admin_user.id, REASON)
    }
    assert {a.related_judgment_id for a in audits} == {origin.id, held_origin.id}
    assert held.id in {s.submission_id for s in outcome.successors}


async def test_repeating_the_confirmation_returns_the_saved_result(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    await _failed(session, contest_problem, team_user, language)
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)
    again = await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)

    assert again.already_completed and again.successors == []
    queued = (await session.scalars(select(SubmissionJudgment).where(SubmissionJudgment.status == "QUEUED"))).all()
    assert len(queued) == 1


async def test_only_the_author_with_permission_may_confirm(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
    judge_user: User,
    another_team_user: User,
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    for stranger in (judge_user, another_team_user):
        with pytest.raises(HTTPException) as denied:
            await prepare_recovery_batch(
                session, running_contest, stranger, filters=FailureFilters(), submission_ids=None
            )
        assert denied.value.status_code == 403
        with pytest.raises(HTTPException) as denied:
            await confirm_recovery_batch(session, running_contest, stranger, batch.id, reason=REASON)
        assert denied.value.status_code == 403


async def test_a_batch_of_another_contest_is_not_found(
    session: AsyncSession,
    running_contest: Contest,
    stopped_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    with pytest.raises(HTTPException) as missing:
        await confirm_recovery_batch(session, stopped_contest, admin_user, batch.id, reason=REASON)
    assert missing.value.status_code in (403, 404)


@pytest.mark.parametrize("reason", ["", "short", "x" * 501])
async def test_invalid_justification_changes_nothing(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
    reason: str,
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    with pytest.raises(HTTPException) as caught:
        await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=reason)
    assert caught.value.status_code == 400 and batch.status == "PREPARED"


async def test_unexpected_error_leaves_the_batch_prepared(
    session: AsyncSession,
    running_contest: Contest,
    contest_problem: Problem,
    team_user: User,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error mid-batch propagates; after the caller's rollback nothing is recorded as done."""
    language = await _make_language(session)
    for _ in range(2):
        await _failed(session, contest_problem, team_user, language)
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    batch_id = batch.id
    await session.commit()
    from web.services.judging_service import failure_recovery_confirm as module

    real = module.queue_rejudge_for_loaded_submission
    calls = 0

    async def flaky(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("audit insert failed")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(module, "queue_rejudge_for_loaded_submission", flaky)
    with pytest.raises(RuntimeError):
        await confirm_recovery_batch(session, running_contest, admin_user, batch_id, reason=REASON)
    await session.rollback()

    await session.refresh(running_contest)
    refreshed = await session.get(JudgmentRecoveryBatch, batch_id, populate_existing=True)
    assert refreshed.status == "PREPARED" and refreshed.recovered_count == 0
    assert (await count_interventions(session, running_contest)).failed == 2
    requested = select(SubmissionJudgmentAudit).where(SubmissionJudgmentAudit.event_type == "REJUDGE_REQUESTED")
    assert not (await session.scalars(requested)).all()


async def test_prune_removes_only_old_prepared_batches(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    language = await _make_language(session)
    await _failed(session, contest_problem, team_user, language)
    old = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    done = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    await confirm_recovery_batch(session, running_contest, admin_user, done.id, reason=REASON)
    await _failed(session, contest_problem, team_user, language)
    fresh = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    old.created_at = NOW - PREPARED_BATCH_TTL - timedelta(days=1)
    done.created_at = old.created_at
    await session.flush()

    removed = await prune_abandoned_batches(session, running_contest, now=NOW)

    assert removed == 1
    remaining = {b.id for b in (await session.scalars(select(JudgmentRecoveryBatch))).all()}
    assert remaining == {done.id, fresh.id}


async def test_cancel_discards_a_preview_only(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    await _failed(session, contest_problem, team_user, await _make_language(session))
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    assert await cancel_recovery_batch(session, running_contest, admin_user, batch.id)
    assert not (await session.scalars(select(JudgmentRecoveryBatchItem))).all()
    assert (await count_interventions(session, running_contest)).failed == 1


async def test_history_names_the_failure_recovery_batch_origin(
    session: AsyncSession, running_contest: Contest, contest_problem: Problem, team_user: User, admin_user: User
) -> None:
    from web.services.judging_service import get_judging_history

    submission, _ = await _failed(session, contest_problem, team_user, await _make_language(session))
    batch = await prepare_recovery_batch(
        session, running_contest, admin_user, filters=FailureFilters(), submission_ids=None
    )
    await confirm_recovery_batch(session, running_contest, admin_user, batch.id, reason=REASON)
    await session.refresh(submission, ["judgments"])

    history = await get_judging_history(session, submission.id, admin_user, running_contest)

    entry = next(e for e in history.entries if e.kind == "rejudge")
    assert entry.request_origin == "failure_recovery_batch"
    assert str(entry.recovery_batch_id) == batch.id and entry.source_batch_id is None
    assert entry.reason == REASON
