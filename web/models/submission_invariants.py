#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Flush-time invariants and the judgment audit hook of the Web submission models.

Moved out of :mod:`web.models.submission` (#391) so the model module stays small.
The ``before_flush`` listener registers when this module is imported, which
:mod:`web.models` does right after the submission models.

The audit hook stamps each ``model_hook`` row with the contest event the current
action is recording, when the action opened a contest event scope on the session
(:data:`CONTEST_EVENT_SESSION_KEY`). Ordinary judging transitions run outside any
scope and stay unlinked.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from shared.enumerations import JudgmentStatus, RoleEnum, Verdict
from shared.timing import compute_timestamp_seconds
from web.models.submission import (
    HumanSubmissionConfirmation,
    Submission,
    SubmissionJudgment,
    SubmissionJudgmentAudit,
    SubmissionTestResult,
    VerdictOverride,
)

#: ``Session.info`` key holding the id of the contest event the current action records.
CONTEST_EVENT_SESSION_KEY = "noca.contest_event_id"


_SUBMISSION_IMMUTABLE_FIELDS = {
    "problem_id",
    "team_id",
    "language_id",
    "source_code",
    "source_hash",
    "source_size_bytes",
}


def _derive_final_verdict(
    confirmations: list[HumanSubmissionConfirmation],
    autojudge_verdict: Verdict | None,
) -> Verdict | None:
    """Derive the final verdict from human confirmations.

    Args:
        confirmations: All non-deleted confirmations for the judgment.
        autojudge_verdict: The verdict produced by the autojudge.

    Returns:
        The derived final verdict, or None if more confirmations are required.

    Raises:
        ValueError: If more than one chief confirmation exists.
    """
    chief_confirmations = [c for c in confirmations if c.is_chief_confirmation]
    if chief_confirmations:
        if len(chief_confirmations) > 1:
            raise ValueError("A judgment can have at most one chief confirmation.")
        return chief_confirmations[0].confirmed_verdict

    non_chief = [c for c in confirmations if not c.is_chief_confirmation]
    if len(non_chief) >= 2 and autojudge_verdict is not None:
        matching = [c for c in non_chief if c.confirmed_verdict == autojudge_verdict]
        if len(matching) >= 2:
            return autojudge_verdict

    return None


def _validate_submission(session: Session, submission: Submission) -> None:
    from web.models.problem import Problem
    from web.models.users import User

    problem = submission.problem or session.get(Problem, submission.problem_id)
    team = submission.team or session.get(User, submission.team_id)

    if problem is None or team is None:
        return

    if team.role != RoleEnum.TEAM:
        raise ValueError("Submission.team must reference a user with TEAM role.")

    if team.contest_id != problem.contest_id:
        raise ValueError("Submission.team and Submission.problem must belong to the same contest.")


def _validate_confirmation(session: Session, confirmation: HumanSubmissionConfirmation) -> None:
    from web.models.users import User

    judgment = confirmation.judgment or session.get(SubmissionJudgment, confirmation.judgment_id)
    judge = confirmation.judge or session.get(User, confirmation.judge_id)

    if judgment is None or judge is None:
        return

    if judge.role not in (RoleEnum.JUDGE, RoleEnum.ADMIN):
        raise ValueError("Only users with JUDGE or ADMIN role can confirm a submission judgment.")

    if judgment.status != JudgmentStatus.DONE:
        raise ValueError("Human confirmations are only allowed after the judgment is DONE.")


def _validate_test_result(session: Session, test_result: SubmissionTestResult) -> None:
    from web.models.problem import ProblemTestCase

    judgment = test_result.judgment or session.get(SubmissionJudgment, test_result.judgment_id)
    test_case = test_result.test_case or session.get(ProblemTestCase, test_result.test_case_id)

    if judgment is None or test_case is None:
        return

    if test_case.problem_id != judgment.submission.problem_id:
        raise ValueError("Submission test results must reference test cases from the submission problem.")


def _append_judgment_audit(session: Session, judgment: SubmissionJudgment) -> None:
    state = inspect(judgment)

    if judgment in session.new:
        event_type = "created"
        from_status = None
        to_status = judgment.status
        from_verdict = None
        to_verdict = judgment.final_verdict
    else:
        tracked_attrs = {
            attr.key
            for attr in state.attrs
            if attr.history.has_changes()
            and attr.key
            in {
                "status",
                "autojudge_verdict",
                "final_verdict",
                "worker_id",
                "started_at",
                "finished_at",
                "error_message",
            }
        }
        if not tracked_attrs:
            return

        status_history = state.attrs.status.history
        final_verdict_history = state.attrs.final_verdict.history
        from_status = status_history.deleted[0] if status_history.deleted else judgment.status
        to_status = status_history.added[0] if status_history.added else judgment.status
        from_verdict = final_verdict_history.deleted[0] if final_verdict_history.deleted else judgment.final_verdict
        to_verdict = final_verdict_history.added[0] if final_verdict_history.added else judgment.final_verdict
        event_type = "updated"

    # Compute contest-relative timestamp_seconds via the session identity map.
    # In web-layer flushes the submission, problem, and contest are typically
    # already cached; session.get() is an O(1) identity-map lookup in that case.
    contest_start: datetime | None = None
    submission = session.get(Submission, judgment.submission_id)
    if submission is not None:
        from web.models.contest import Contest
        from web.models.problem import Problem

        problem = session.get(Problem, submission.problem_id)
        if problem is not None:
            contest = session.get(Contest, problem.contest_id)
            if contest is not None:
                contest_start = contest.start_time

    now = datetime.now(UTC)

    session.add(
        SubmissionJudgmentAudit(
            judgment=judgment,
            submission_id=judgment.submission_id,
            event_source="model_hook",
            event_type=event_type,
            from_status=from_status,
            to_status=to_status,
            from_verdict=from_verdict,
            to_verdict=to_verdict,
            created_at=now,
            timestamp_seconds=compute_timestamp_seconds(contest_start, now) if contest_start else None,
            contest_event_id=session.info.get(CONTEST_EVENT_SESSION_KEY),
        )
    )


@event.listens_for(Session, "before_flush")
def _maintain_submission_model_invariants(
    session: Session,
    flush_context: object,
    instances: object,
) -> None:
    affected_judgments: set[SubmissionJudgment] = set()

    for obj in session.new.union(session.dirty):
        if isinstance(obj, Submission):
            _validate_submission(session, obj)

            if obj in session.dirty:
                state = inspect(obj)
                changed_fields = {
                    field_name
                    for field_name in _SUBMISSION_IMMUTABLE_FIELDS
                    if state.attrs[field_name].history.has_changes()
                }
                if changed_fields:
                    changed_list = ", ".join(sorted(changed_fields))
                    raise ValueError(f"Submission is immutable after creation. Changed fields: {changed_list}.")

        elif isinstance(obj, SubmissionJudgment):
            affected_judgments.add(obj)

            if obj.status == JudgmentStatus.DONE and obj.autojudge_verdict is None:
                raise ValueError("SubmissionJudgment.autojudge_verdict must be set when status is DONE.")

        elif isinstance(obj, HumanSubmissionConfirmation):
            _validate_confirmation(session, obj)
            if obj.judgment is not None:
                affected_judgments.add(obj.judgment)

        elif isinstance(obj, SubmissionTestResult):
            _validate_test_result(session, obj)

        elif isinstance(obj, VerdictOverride):
            from web.models.contest import Contest
            from web.models.problem import Problem
            from web.models.users import User

            submission = obj.submission or session.get(Submission, obj.submission_id)
            if submission is not None:
                problem = submission.problem or session.get(Problem, submission.problem_id)
                if problem is not None:
                    contest = session.get(Contest, problem.contest_id)
                    if contest is not None:
                        overrider = session.get(User, obj.overridden_by)
                        is_admin = overrider is not None and overrider.role == RoleEnum.ADMIN
                        if not is_admin and contest.chief_judge_id != obj.overridden_by:
                            raise ValueError(
                                "Only the contest chief judge or a contest admin may create a VerdictOverride."
                            )

            judgment = obj.judgment if obj.judgment is not None else session.get(SubmissionJudgment, obj.judgment_id)
            if judgment is not None:
                affected_judgments.add(judgment)

    for obj in session.deleted:
        if isinstance(obj, HumanSubmissionConfirmation) and obj.judgment is not None:
            affected_judgments.add(obj.judgment)
        elif isinstance(obj, VerdictOverride):
            judgment = obj.judgment if obj.judgment is not None else session.get(SubmissionJudgment, obj.judgment_id)
            if judgment is not None:
                affected_judgments.add(judgment)

    for judgment in affected_judgments:
        if judgment.status == JudgmentStatus.SUPERSEDED:
            # The archived verdict is history, including autojudge-only verdicts
            # written directly by a worker without human confirmations.
            continue
        overrides = [override for override in judgment.overrides if override not in session.deleted]
        overrides += [
            override
            for override in session.new
            if isinstance(override, VerdictOverride)
            and override.judgment_id == judgment.id
            and override not in overrides
        ]

        if overrides:
            latest_override = max(overrides, key=lambda override: override.created_at.replace(tzinfo=None))
            judgment.final_verdict = latest_override.new_verdict
        else:
            confirmations = [
                confirmation for confirmation in judgment.confirmations if confirmation not in session.deleted
            ]

            if len(confirmations) > 3:
                raise ValueError("A judgment can have at most three human confirmations.")

            judge_ids = [confirmation.judge_id for confirmation in confirmations]
            if len(judge_ids) != len(set(judge_ids)):
                raise ValueError("A judge can confirm a given judgment only once.")

            judgment.final_verdict = _derive_final_verdict(confirmations, judgment.autojudge_verdict)

    for obj in session.new.union(session.dirty):
        if isinstance(obj, SubmissionJudgment):
            _append_judgment_audit(session, obj)
