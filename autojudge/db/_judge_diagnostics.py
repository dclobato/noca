#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Worker writes for the diagnostics history of judgments, in both judge modes.

A dispatch row is opened as soon as the pipeline claims its owner and closed by
``dispatch_job`` once the whole job ended. Case rows are written inside the
transaction that already records the case result whenever there is one, so
diagnostics add no commit; the standalone writer covers cases with no result
row of their own (Arena AC cases, attempts that ended in an exception).
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from sqlalchemy import DateTime, Insert, Integer, String, Table, case, insert, literal, select, update
from sqlalchemy.sql.elements import ColumnElement

from autojudge.db._base import AttemptClaim, _DatabaseBase, _utcnow
from autojudge.interactive_metrics import CaseAttemptTiming
from autojudge.standard_case_attempts import StandardCaseAttempt
from autojudge.types import JudgmentOwnershipLost, QueueEntry
from shared.db_schema import (
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    judge_case_attempts,
    judge_dispatches,
    problems,
    solution_test_runs,
    submission_judgments,
    submissions,
)
from shared.enumerations import (
    DispatchEndReason,
    DispatchState,
    JudgeMode,
    JudgmentStatus,
    ProblemValidatorType,
    QueueEntrySource,
)

AttemptTarget = Literal["submission", "solution_test"]
DispatchOutcome = Literal["finished", "ownership_lost", "error"]


def _owner(domain: str, attempt_target: AttemptTarget) -> tuple[Table, str]:
    """Return the owner table and the matching ``judge_dispatches`` column."""
    if attempt_target == "solution_test":
        return solution_test_runs, "solution_test_run_id"
    if domain == "arena":
        return arena_submission_judgments, "arena_judgment_id"
    return submission_judgments, "submission_judgment_id"


def _judge_mode_of(owner: Table) -> ColumnElement[Any]:
    """Return a scalar subquery giving the owner's judge mode from its problem.

    ``validator_type`` is the problem's stored, immutable validation strategy and
    the same column ``prepare_custom_validator`` decides the pipeline from, so the
    mode is known before the dispatch compiles anything.
    """
    if owner is solution_test_runs:
        validator_type = select(problems.c.validator_type).where(problems.c.id == owner.c.problem_id)
    elif owner is arena_submission_judgments:
        validator_type = (
            select(arena_problems.c.validator_type)
            .join(arena_submissions, arena_submissions.c.problem_id == arena_problems.c.id)
            .where(arena_submissions.c.id == owner.c.submission_id)
        )
    else:
        validator_type = (
            select(problems.c.validator_type)
            .join(submissions, submissions.c.problem_id == problems.c.id)
            .where(submissions.c.id == owner.c.submission_id)
        )
    return case(
        (validator_type.scalar_subquery() == ProblemValidatorType.INTERACTIVE, JudgeMode.INTERACTIVE.value),
        else_=JudgeMode.STANDARD.value,
    )


def case_attempt_values(
    *, timing: CaseAttemptTiming, test_case_ordinal: int, attempt_number: int, result: Any
) -> dict[str, Any]:
    """Build one interactive ``judge_case_attempts`` row from a finished attempt.

    Args:
        timing: Dispatch and timing of the attempt.
        test_case_ordinal: 1-based ordinal of the parametrizing test case.
        attempt_number: 1, or 2 for the retry after an unclean validator exit.
        result: The InteractiveAttemptResult of the attempt.

    Returns:
        Column values ready for an insert.
    """
    phases = result.phases
    traffic = result.traffic
    return {
        "id": str(uuid.uuid4()),
        "dispatch_id": timing.dispatch_id,
        "test_case_ordinal": test_case_ordinal,
        "attempt_number": attempt_number,
        "started_at": timing.started_at,
        "finished_at": timing.finished_at,
        "duration_ms": timing.duration_ms,
        "acquire_ms": timing.acquire_ms,
        "setup_ms": phases.setup_ms if phases is not None else None,
        "conversation_ms": phases.conversation_ms if phases is not None else None,
        "finalize_ms": phases.finalize_ms if phases is not None else None,
        "wall_time_ms": result.wall_time_ms,
        "memory_kb": result.memory_kb,
        "verdict": result.classification.verdict,
        "crash_reason": result.crash_reason,
        "watchdog_stalled_side": result.watchdog_stalled_side,
        "user_lines": traffic.user_lines,
        "validator_lines": traffic.validator_lines,
        "user_bytes": traffic.user_bytes,
        "validator_bytes": traffic.validator_bytes,
    }


def standard_case_attempt_values(attempt: StandardCaseAttempt) -> dict[str, Any]:
    """Build one standard ``judge_case_attempts`` row.

    Phases, bridge counters, crash reason and stalled side do not exist in the
    standard pipeline and stay NULL; they are never written as zero.

    Args:
        attempt: The finished (or failed) case attempt.

    Returns:
        Column values ready for an insert.
    """
    result = attempt.result
    return {
        "id": str(uuid.uuid4()),
        "dispatch_id": attempt.dispatch_id,
        "test_case_ordinal": attempt.ordinal,
        "attempt_number": attempt.attempt_number,
        "started_at": attempt.started_at,
        "finished_at": attempt.finished_at,
        "duration_ms": attempt.duration_ms,
        "wall_time_ms": result.total_wall_time_ms if result is not None else None,
        "memory_kb": result.peak_memory_kb if result is not None else None,
        "output_bytes": result.peak_output_bytes if result is not None else None,
        "repetitions_run": result.runs if result is not None else None,
        # A case that ran but whose output checker failed internally keeps its
        # measurements, without a verdict (#381).
        "verdict": result.verdict if result is not None and attempt.failure_reason is None else None,
        "failure_reason": attempt.failure_reason.value if attempt.failure_reason is not None else None,
    }


def standard_case_attempt_insert(attempt: StandardCaseAttempt) -> Insert:
    """Return the insert of one standard case row, for a caller's already claim-fenced transaction."""
    return judge_case_attempts.insert().values(**standard_case_attempt_values(attempt))


class _JudgeDiagnosticsMixin(_DatabaseBase):
    """Open and close dispatch rows and record standard case attempts."""

    async def open_judge_dispatch(
        self,
        *,
        domain: str,
        owner_id: str,
        attempt_token: str,
        queue_entry: QueueEntry,
        attempt_target: AttemptTarget = "submission",
    ) -> str:
        """Record that this dispatch claimed its owner.

        Called right after the pipeline's ``set_*_dispatched``, before anything
        that can fail, so compilation errors and infrastructure failures are
        recorded too. The owner row is locked while it still carries this
        attempt's claim, so the whole transaction is serialized with any dispatch
        that would take the run over: a successor's claim waits for this commit,
        and a lost claim records nothing. Under that lock the insert copies
        ``started_at`` and ``worker_id`` from the owner row, derives the judge
        mode from the problem, and earlier dispatches of the same owner still
        marked active are abandoned; their ``finished_at`` stays unknown rather
        than being invented.

        Args:
            domain: ``"contest"`` or ``"arena"`` identity domain.
            owner_id: Judgment UUID, or solution-test run UUID.
            attempt_token: Claim stamped by this attempt's dispatch.
            queue_entry: How the job reached the queue for this dispatch.
            attempt_target: Whether the owner is a judgment or a solution test.

        Returns:
            The new dispatch id.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the run.
        """
        owner, owner_column = _owner(domain, attempt_target)
        claim = AttemptClaim(owner, owner_id, attempt_token)
        held = await self._conn.scalar(select(owner.c.id).where(self._claim_predicate(claim)).with_for_update())
        if held is None:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(
                f"Run {owner_id} was claimed by another attempt before its dispatch was recorded"
            )
        dispatch_id = str(uuid.uuid4())
        if queue_entry.requeued_at is not None:
            queued_at: ColumnElement[Any] = literal(queue_entry.requeued_at, DateTime(timezone=True))
            source = QueueEntrySource.REAPER_REQUEUE
        else:
            queued_at = owner.c.created_at
            source = QueueEntrySource.CREATED
        columns = {
            "id": literal(dispatch_id, String(36)),
            owner_column: literal(owner_id, String(36)),
            "judge_mode": _judge_mode_of(owner),
            "attempt_token": literal(attempt_token, String(72)),
            "worker_id": owner.c.worker_id,
            "requeue_count": literal(queue_entry.requeue_count, Integer),
            "queued_at": queued_at,
            "queued_at_source": literal(source.value, String(16)),
            "dispatched_at": owner.c.started_at,
            "state": literal(DispatchState.ACTIVE.value, String(16)),
        }
        source_select = select(*(expression.label(name) for name, expression in columns.items())).where(
            self._claim_predicate(claim),
            owner.c.started_at.is_not(None),
        )
        inserted = await self._conn.execute(insert(judge_dispatches).from_select(list(columns), source_select))
        if inserted.rowcount == 0:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(
                f"Run {owner_id} was claimed by another attempt before its dispatch was recorded"
            )
        await self._conn.execute(
            update(judge_dispatches)
            .where(
                judge_dispatches.c[owner_column] == owner_id,
                judge_dispatches.c.id != dispatch_id,
                judge_dispatches.c.state == DispatchState.ACTIVE.value,
            )
            .values(
                state=DispatchState.ABANDONED.value,
                end_reason=DispatchEndReason.SUPERSEDED.value,
            )
        )
        await self._conn.commit()
        await self._invalidate_history(dispatch_id=dispatch_id)
        return dispatch_id

    async def mark_dispatch_cases_started(self, dispatch_id: str) -> None:
        """Stamp when the dispatch's case loop started; later calls keep the first value."""
        await self._conn.execute(
            update(judge_dispatches)
            .where(judge_dispatches.c.id == dispatch_id, judge_dispatches.c.cases_started_at.is_(None))
            .values(cases_started_at=_utcnow())
        )
        await self._conn.commit()
        await self._invalidate_history(dispatch_id=dispatch_id)

    async def note_interactive_validator_failure(self, dispatch_id: str) -> None:
        """Record that the case loop ended because the validator failed twice.

        The dispatch stays open: the owner's terminal write still follows, and
        :meth:`close_judge_dispatch` turns this note into the final state.
        """
        await self._conn.execute(
            update(judge_dispatches)
            .where(
                judge_dispatches.c.id == dispatch_id,
                judge_dispatches.c.state == DispatchState.ACTIVE.value,
            )
            .values(end_reason=DispatchEndReason.VALIDATOR_FAILURE.value)
        )
        await self._conn.commit()
        await self._invalidate_history(dispatch_id=dispatch_id)

    async def close_judge_dispatch(self, attempt_token: str, outcome: DispatchOutcome) -> None:
        """Record the observed end of the dispatch stamped with ``attempt_token``.

        Called once the whole job has ended, after the owner's terminal write,
        so a dispatch is only ``completed`` when its verdict was persisted.
        ``finished`` becomes ``completed``/``verdict``; it becomes ``interrupted``
        when the case loop noted a validator failure, or ``interrupted``/
        ``judge_failed`` when the pipeline persisted ``FAILED`` on an owner it
        still holds. The other outcomes become ``interrupted`` with that reason.
        A job that never opened a dispatch matches no row.

        Deliberately not fenced on the claim: the row belongs to this dispatch
        alone, and an attempt that lost the run still knows when it stopped.
        A dispatch a successor already abandoned keeps that state and reason and
        only gains its real end time, which is what shows the discarded work.

        Args:
            attempt_token: Claim stamped by the dispatch, unique per row.
            outcome: How the job ended.
        """
        column = judge_dispatches.c
        abandoned = column.state == DispatchState.ABANDONED.value
        if outcome == "finished":
            noted_failure = column.end_reason == DispatchEndReason.VALIDATOR_FAILURE.value
            persisted_failed = self._owner_failed_under(attempt_token)
            state: ColumnElement[Any] = case(
                (abandoned, column.state),
                (noted_failure | persisted_failed, DispatchState.INTERRUPTED.value),
                else_=DispatchState.COMPLETED.value,
            )
            end_reason: ColumnElement[Any] = case(
                (abandoned | noted_failure, column.end_reason),
                (persisted_failed, DispatchEndReason.JUDGE_FAILED.value),
                else_=DispatchEndReason.VERDICT.value,
            )
        else:
            reason = DispatchEndReason.OWNERSHIP_LOST if outcome == "ownership_lost" else DispatchEndReason.ERROR
            state = case((abandoned, column.state), else_=DispatchState.INTERRUPTED.value)
            end_reason = case((abandoned, column.end_reason), else_=reason.value)
        # Closing runs after whatever ended the job, which may have left the
        # transaction aborted; every earlier write of the job is committed.
        await self._conn.rollback()
        await self._conn.execute(
            update(judge_dispatches)
            .where(column.attempt_token == attempt_token, column.finished_at.is_(None))
            .values(finished_at=_utcnow(), state=state, end_reason=end_reason)
        )
        await self._conn.commit()
        await self._invalidate_history(attempt_token=attempt_token)

    @staticmethod
    def _owner_failed_under(attempt_token: str) -> ColumnElement[bool]:
        """Return whether the dispatch's owner, still claimed by this token, is ``FAILED``."""
        column = judge_dispatches.c
        checks = [
            (column.submission_judgment_id, submission_judgments),
            (column.arena_judgment_id, arena_submission_judgments),
            (column.solution_test_run_id, solution_test_runs),
        ]
        failed: ColumnElement[bool] | None = None
        for owner_column, owner in checks:
            owner_failed = (
                select(owner.c.id)
                .where(
                    owner.c.id == owner_column,
                    owner.c.attempt_token == attempt_token,
                    owner.c.status == JudgmentStatus.FAILED.value,
                )
                .exists()
            )
            failed = owner_failed if failed is None else failed | owner_failed
        assert failed is not None
        return failed

    async def record_standard_case_attempt(
        self,
        attempt: StandardCaseAttempt,
        *,
        domain: str,
        owner_id: str,
        attempt_token: str,
        attempt_target: AttemptTarget = "submission",
    ) -> None:
        """Insert and commit one standard case row while this attempt owns the run.

        For cases with no result row to share a transaction with: Arena AC
        cases, and attempts that ended in an exception. The run row is locked
        on the claim first (``_lock_claim``), and the insert is also fenced on
        it in the same statement. On any failure the transaction is
        rolled back before propagating, so the shared connection stays usable
        for the retry and the terminal write; every earlier write of the job is
        already committed.

        Args:
            attempt: The case attempt to record.
            domain: ``"contest"`` or ``"arena"`` identity domain.
            owner_id: Judgment UUID, or solution-test run UUID.
            attempt_token: Claim stamped by this attempt's dispatch.
            attempt_target: Whether the owner is a judgment or a solution test.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the run.
        """
        owner, _column = _owner(domain, attempt_target)
        values = standard_case_attempt_values(attempt)
        claim = AttemptClaim(owner, owner_id, attempt_token)
        lost = f"Discarded case {attempt.ordinal} diagnostics of run {owner_id}: the run was claimed by another attempt"
        try:
            await self._lock_claim(claim, lost)
            inserted = await self._conn.execute(
                judge_case_attempts.insert().from_select(
                    list(values), self._claimed_insert_source(judge_case_attempts, values, claim)
                )
            )
            if inserted.rowcount == 0:
                raise JudgmentOwnershipLost(lost)
            await self._conn.commit()
            await self._invalidate_history(attempt_token=attempt_token)
        except Exception:
            await self._conn.rollback()
            raise

    async def _insert_case_attempt(
        self,
        *,
        timing: CaseAttemptTiming | None,
        test_case_ordinal: int | None,
        attempt_number: int,
        result: Any,
    ) -> None:
        """Add an interactive case row to the caller's open transaction; the caller commits."""
        if timing is None or test_case_ordinal is None:
            return
        await self._conn.execute(
            judge_case_attempts.insert().values(
                **case_attempt_values(
                    timing=timing,
                    test_case_ordinal=test_case_ordinal,
                    attempt_number=attempt_number,
                    result=result,
                )
            )
        )
