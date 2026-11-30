#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
autojudge/db/_judgment.py

Mixin for judgment state machine transitions and balloon task creation.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import delete, or_, true

from autojudge.db._base import JUDGMENT_DISPATCHABLE_STATUSES, AttemptClaim, _utcnow
from autojudge.db._judgment_progress import progress_clock
from autojudge.db._judgment_recovery import _JudgmentRecoveryMixin
from autojudge.recovery_policy import max_attempts as claim_ceiling
from autojudge.types import JobNotDispatchable, JudgmentOwnershipLost, QueuedSubmission
from shared.db_schema import submission_interactive_attempts as _submission_interactive_attempt
from shared.db_schema import submission_judgments as _submission_judgment
from shared.db_schema import submission_test_results as _submission_test_result
from shared.enumerations import JudgmentStatus, Verdict
from shared.services.balloon_reconciliation import reconcile_problem_balloons

logger = logging.getLogger(__name__)


class _JudgmentMixin(_JudgmentRecoveryMixin):
    """Judgment status transitions and related task creation."""

    async def set_judgment_dispatched(
        self,
        judgment_id: str,
        worker_id: str,
        attempt_token: str,
        contest_start_time: datetime | None = None,
        max_requeues: int | None = None,
        stale_after_seconds: float | None = None,
    ) -> None:
        """
        Mark judgment as picked up by this attempt (DISPATCHED) and claim it.

        Retry-safe: clears partial per-test-case rows and stale runtime
        metadata so the same judgment can be processed again from scratch.

        Fenced on a non-terminal status, and the fence runs *before* the
        deletes: a dequeue that raced with the judgment's own completion must
        not reset the row or delete its finished results. That fence is
        deliberately not a claim — ``DISPATCHED``/``JUDGING`` are accepted,
        because taking a judgment over from a stalled attempt is exactly what
        the reaper's requeue is for. ``attempt_token`` is the claim: stamping it
        here revokes any older attempt's right to write, since every later write
        of an attempt is fenced on the token it stamped.

        Args:
            judgment_id: UUID of the judgment.
            worker_id: Stable worker identity string.
            attempt_token: Attempt-scoped claim for this dispatch.
            contest_start_time: Used for audit timestamp_seconds computation.
            max_requeues: Retries allowed after the initial attempt. When given,
                the claim also spends one unit of the durable attempt budget and is
                refused once the budget is spent. A refusal never revokes the attempt
                that owns the row: the judgment is held only when that attempt
                provably ended (it recorded its failure, its dispatch closed, or its
                progress checkpoint expired). A held judgment, or one waiting for its
                ``retry_not_before``, is never claimable.
            stale_after_seconds: Maximum inactivity before an exhausted attempt
                can be held, even if its Valkey state was lost.

        Raises:
            JobNotDispatchable: If the judgment is terminal, held, waiting for its
                retry window, or out of attempt budget.
        """
        now = _utcnow()
        state = await self._get_judgment_state(judgment_id)
        budget_fence = (
            [_submission_judgment.c.operational_attempt_count < claim_ceiling(max_requeues)]
            if max_requeues is not None
            else []
        )
        result = await self._conn.execute(
            _submission_judgment.update()
            .where(
                _submission_judgment.c.id == judgment_id,
                _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
                _submission_judgment.c.held_at.is_(None),
                or_(
                    _submission_judgment.c.retry_not_before.is_(None),
                    _submission_judgment.c.retry_not_before <= now,
                ),
                *budget_fence,
            )
            .values(
                status=JudgmentStatus.DISPATCHED,
                worker_id=worker_id,
                attempt_token=attempt_token,
                operational_attempt_count=_submission_judgment.c.operational_attempt_count + 1,
                last_progress_at=progress_clock(self._conn),
                # The previous failure's deadline has served its purpose (this claim passed it). Keeping it
                # would read as "this attempt already failed" to the refused-claim hold. The reason stays.
                retry_not_before=None,
                started_at=now,
                finished_at=None,
                autojudge_verdict=None,
                final_verdict=None,
                test_data_generation=None,
                compile_log=None,
                max_wall_time_ms=None,
                max_memory_kb=None,
                min_wall_time_ms=None,
                min_memory_kb=None,
                error_message=None,
            )
        )
        if result.rowcount == 0:
            await self._conn.rollback()
            if max_requeues is not None and await self._hold_if_last_attempt_ended(
                judgment_id,
                max_requeues=max_requeues,
                contest_start_time=contest_start_time,
                stale_after_seconds=stale_after_seconds,
            ):
                raise JobNotDispatchable(f"Judgment {judgment_id} spent its attempt budget and its last attempt ended")
            raise JobNotDispatchable(f"Judgment {judgment_id} is no longer dispatchable (status {state['status']})")

        await self._conn.execute(
            delete(_submission_test_result).where(_submission_test_result.c.judgment_id == judgment_id)
        )
        await self._conn.execute(
            delete(_submission_interactive_attempt).where(_submission_interactive_attempt.c.judgment_id == judgment_id)
        )
        await self._insert_judgment_audit(
            judgment_id=judgment_id,
            submission_id=state["submission_id"],
            event_type="STATUS_CHANGE",
            from_status=state["status"],
            to_status=JudgmentStatus.DISPATCHED,
            from_verdict=state["autojudge_verdict"],
            to_verdict=state["autojudge_verdict"],
            message=f"Worker {worker_id} dispatched judgment",
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)

    async def record_contest_test_data_generation(
        self, judgment_id: str, attempt_token: str, test_data_generation: int
    ) -> None:
        """Record the snapshot generation while this attempt still owns the judgment.

        Args:
            judgment_id: The Web judgment that loaded the snapshot.
            attempt_token: The claim stamped on dispatch.
            test_data_generation: The snapshot's artifact generation.

        Raises:
            JudgmentOwnershipLost: The judgment is terminal or the claim changed.
        """
        result = await self._conn.execute(
            _submission_judgment.update()
            .where(
                self._claim_predicate(AttemptClaim(_submission_judgment, judgment_id, attempt_token)),
                _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
            )
            .values(test_data_generation=test_data_generation)
        )
        if result.rowcount == 0:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(f"Judgment {judgment_id} was claimed by another attempt")
        await self._conn.commit()

    async def set_judgment_judging(
        self,
        judgment_id: str,
        attempt_token: str,
        contest_start_time: datetime | None = None,
    ) -> None:
        """
        Mark judgment as actively running test cases (JUDGING).

        Fenced on the claim and on a non-terminal status, so a judgment that is
        already terminal is never moved back to ``JUDGING`` (#372).

        Args:
            judgment_id: UUID of the judgment.
            attempt_token: Claim stamped by this attempt's dispatch.
            contest_start_time: Used for audit timestamp_seconds computation.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the judgment
                or it is already terminal.
        """
        state = await self._get_judgment_state(judgment_id)
        result = await self._conn.execute(
            _submission_judgment.update()
            .where(
                self._claim_predicate(AttemptClaim(_submission_judgment, judgment_id, attempt_token)),
                _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
            )
            .values(status=JudgmentStatus.JUDGING)
        )
        if result.rowcount == 0:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(f"Judgment {judgment_id} was claimed by another attempt")
        await self._insert_judgment_audit(
            judgment_id=judgment_id,
            submission_id=state["submission_id"],
            event_type="STATUS_CHANGE",
            from_status=state["status"],
            to_status=JudgmentStatus.JUDGING,
            from_verdict=state["autojudge_verdict"],
            to_verdict=state["autojudge_verdict"],
            message="Worker started test-case execution",
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)

    async def set_judgment_done(
        self,
        judgment_id: str,
        verdict: Verdict,
        *,
        autojudge_only: bool,
        attempt_token: str,
        contest_start_time: datetime | None = None,
        compile_log: str | None = None,
        max_wall_time_ms: int | None = None,
        max_memory_kb: int | None = None,
        min_wall_time_ms: int | None = None,
        min_memory_kb: int | None = None,
    ) -> None:
        """
        Write final verdict and mark judgment as DONE.

        Fenced on this attempt's claim, so a verdict is only ever written by the
        attempt that owns the judgment. Without the fence a stalled attempt
        finishing late would overwrite its replacement's verdict and append a
        second terminal audit row. Also fenced on a non-terminal status, so a
        terminal judgment that still carries the token is never revived (#372).

        Args:
            judgment_id: UUID of the judgment.
            verdict: The autojudge verdict to persist.
            autojudge_only: Whether to also set final_verdict immediately.
            attempt_token: Claim stamped by this attempt's dispatch.
            contest_start_time: Used for audit timestamp_seconds computation.
            compile_log: Compiler output to persist (may be None).
            max_wall_time_ms: Worst-case wall time across test cases.
            max_memory_kb: Peak memory across test cases.
            min_wall_time_ms: Best-case wall time across test cases.
            min_memory_kb: Minimum memory across test cases.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the judgment
                or it is already terminal.
        """
        now = _utcnow()
        state = await self._get_judgment_state(judgment_id)
        result = await self._conn.execute(
            _submission_judgment.update()
            .where(
                self._claim_predicate(AttemptClaim(_submission_judgment, judgment_id, attempt_token)),
                _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
            )
            .values(
                status=JudgmentStatus.DONE,
                autojudge_verdict=verdict,
                final_verdict=verdict if autojudge_only else None,
                compile_log=compile_log,
                max_wall_time_ms=max_wall_time_ms,
                max_memory_kb=max_memory_kb,
                min_wall_time_ms=min_wall_time_ms,
                min_memory_kb=min_memory_kb,
                finished_at=now,
            )
        )
        if result.rowcount == 0:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(f"Judgment {judgment_id} was claimed by another attempt")
        await self._insert_judgment_audit(
            judgment_id=judgment_id,
            submission_id=state["submission_id"],
            event_type="STATUS_CHANGE",
            from_status=state["status"],
            to_status=JudgmentStatus.DONE,
            from_verdict=state["autojudge_verdict"],
            to_verdict=verdict,
            message="Worker finalized judgment",
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)

    async def set_judgment_failed(
        self,
        judgment_id: str,
        error_message: str,
        contest_start_time: datetime | None = None,
        attempt_token: str | None = None,
    ) -> None:
        """
        Mark judgment as FAILED due to an internal judge error.

        Not a CE — the contestant is not at fault. The submission can be
        rejudged once the underlying issue is resolved.

        Fenced twice. On a non-terminal status, so a losing attempt cannot stamp
        ``FAILED`` over a verdict already committed; and, when the caller knows
        its ``attempt_token``, on a claim that is either this attempt's or absent
        — a judgment claimed by *another* attempt is that attempt's to finish,
        while an unclaimed one (the job failed before dispatch could stamp it)
        is legitimately ours to fail. A fenced-out call is a logged no-op, and
        writes no audit row for a transition that did not happen.

        Args:
            judgment_id: UUID of the judgment.
            error_message: Internal error description for admins.
            contest_start_time: Used for audit timestamp_seconds computation.
            attempt_token: Claim stamped by this attempt's dispatch, when it got
                as far as dispatching.
        """
        # A prior statement (e.g. a poison-pill INSERT) may have left the
        # transaction aborted; roll back so the state read and UPDATE below run
        # in a clean one and the judgment can reach a terminal state.
        await self._conn.rollback()
        now = _utcnow()
        state = await self._get_judgment_state(judgment_id)
        claim_filter = (
            or_(
                _submission_judgment.c.attempt_token.is_(None),
                _submission_judgment.c.attempt_token == attempt_token,
            )
            if attempt_token is not None
            else true()
        )
        result = await self._conn.execute(
            _submission_judgment.update()
            .where(
                _submission_judgment.c.id == judgment_id,
                _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
                _submission_judgment.c.held_at.is_(None),
                claim_filter,
            )
            .values(status=JudgmentStatus.FAILED, error_message=error_message, finished_at=now)
        )
        if result.rowcount == 0:
            logger.warning(
                "Judgment %s already terminal; not overwriting it with FAILED: %s",
                judgment_id,
                error_message,
            )
            await self._conn.commit()
            await self._invalidate_history(judgment_id=judgment_id)
            return
        await self._insert_judgment_audit(
            judgment_id=judgment_id,
            submission_id=state["submission_id"],
            event_type="STATUS_CHANGE",
            from_status=state["status"],
            to_status=JudgmentStatus.FAILED,
            from_verdict=state["autojudge_verdict"],
            to_verdict=state["autojudge_verdict"],
            message=error_message,
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)

    async def create_balloon_task_if_needed(self, submission: QueuedSubmission, verdict: Verdict) -> bool:
        """Reconcile the verified current solve and report whether a delivery was created."""
        if verdict not in (Verdict.AC, Verdict.PE):
            return False
        created = await reconcile_problem_balloons(
            self._conn,
            submission.problem_id,
            submission_id=submission.submission_id,
            judgment_id=submission.judgment_id,
        )
        await self._conn.commit()
        return bool(created)
