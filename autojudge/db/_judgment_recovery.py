#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
autojudge/db/_judgment_recovery.py

Mixin holding the durable infrastructure-recovery state of Web judgments: the
attempt budget, the retry deadline, and the operator hold. It mirrors the Arena
recovery methods on ``arena_submission_judgments`` and leaves the verdict alone:
an operational failure never becomes a verdict or a ``FAILED`` row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import or_, select, update

from autojudge.db._base import JUDGMENT_DISPATCHABLE_STATUSES, AttemptClaim, _utcnow
from autojudge.db._judgment_progress import _JudgmentProgressMixin, progress_clock
from autojudge.recovery_policy import RETRY_EXHAUSTED_HOLD_REASON, is_exhausted, next_retry_at
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import judge_dispatches as _judge_dispatches
from shared.db_schema import submission_judgments as _submission_judgment
from shared.enumerations import DispatchState, JudgmentStatus

OPERATIONAL_HOLD_EVENT = "OPERATIONAL_HOLD"
"""Audit ``event_type`` written when a judgment enters an operator hold."""


class _JudgmentRecoveryMixin(_JudgmentProgressMixin):
    """Attempt budget, retry deadline and operator hold of Web judgments."""

    async def _hold_if_last_attempt_ended(
        self,
        judgment_id: str,
        *,
        max_requeues: int,
        contest_start_time: datetime | None,
        stale_after_seconds: float | None = None,
    ) -> bool:
        """Hold a budget-exhausted judgment, but only once its last attempt provably ended.

        Called when a claim was refused. Refusing is always safe; holding is not,
        because a hold clears the claim of the attempt that owns the row. The last
        authorized attempt may still be running healthily (the queue lost its
        state and the reconciler rebuilt the job), and it must be allowed to
        finish, so exhaustion alone never holds.

        The attempt counts as ended when it recorded an operational failure (its
        ``retry_not_before`` is set) or its recorded dispatch is no longer
        ``active`` (interrupted, abandoned or completed without a verdict). A
        crashed attempt can also be held after its durable checkpoint expires,
        independently of dispatch diagnostics and disposable queue state.

        Args:
            judgment_id: Judgment whose claim was refused.
            max_requeues: Retries allowed after the initial attempt.
            contest_start_time: Used for audit timestamp_seconds computation.
            stale_after_seconds: Maximum inactivity of the exhausted attempt.

        Returns:
            ``True`` when the judgment was held by this call.
        """
        await self._conn.rollback()
        row = (
            (
                await self._conn.execute(
                    select(
                        _submission_judgment.c.submission_id,
                        _submission_judgment.c.status,
                        _submission_judgment.c.operational_attempt_count,
                        _submission_judgment.c.retry_not_before,
                        _submission_judgment.c.attempt_token,
                        _submission_judgment.c.last_progress_at,
                    )
                    .where(
                        _submission_judgment.c.id == judgment_id,
                        _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
                        _submission_judgment.c.held_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or not is_exhausted(int(row["operational_attempt_count"]), max_requeues):
            await self._conn.rollback()
            return False
        if row["retry_not_before"] is None and not await self._dispatch_ended(row["attempt_token"]):
            if stale_after_seconds is None:
                await self._conn.rollback()
                return False
            # Read wall time after acquiring the lock. PostgreSQL now() would
            # retain transaction-start time, including an earlier lock wait.
            now = await self._conn.scalar(select(progress_clock(self._conn)))
            assert isinstance(now, datetime)
            last_progress = row["last_progress_at"]
            if last_progress is None:
                # Missing evidence gets a full grace period, never an old
                # started_at or a best-effort diagnostics timestamp.
                await self._conn.execute(
                    update(_submission_judgment)
                    .where(_submission_judgment.c.id == judgment_id)
                    .values(last_progress_at=now)
                )
                await self._conn.commit()
                await self._invalidate_history(judgment_id=judgment_id)
                return False
            if now.replace(tzinfo=UTC) - last_progress.replace(tzinfo=UTC) <= timedelta(seconds=stale_after_seconds):
                await self._conn.rollback()
                return False
        await self._hold_row(
            judgment_id,
            submission_id=str(row["submission_id"]),
            status=JudgmentStatus(row["status"]),
            reason=RETRY_EXHAUSTED_HOLD_REASON,
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)
        return True

    async def _dispatch_ended(self, attempt_token: str | None) -> bool:
        """Report whether the recorded dispatch of this claim stopped without owning the row any more."""
        if attempt_token is None:
            return False
        state = await self._conn.scalar(
            select(_judge_dispatches.c.state).where(_judge_dispatches.c.attempt_token == attempt_token)
        )
        return state is not None and state != DispatchState.ACTIVE.value

    async def _hold_row(
        self,
        judgment_id: str,
        *,
        submission_id: str,
        status: JudgmentStatus,
        reason: str,
        contest_start_time: datetime | None,
        last_reason: str | None = None,
    ) -> None:
        """Write the hold and its audit row; the caller owns the row lock and the commit.

        The attempt claim is cleared, so a zombie attempt of the held row can no
        longer write a verdict through the claim fence.
        """
        values: dict[str, object] = {
            "held_at": _utcnow(),
            "hold_reason": reason,
            "retry_not_before": None,
            "attempt_token": None,
            "worker_id": None,
        }
        if last_reason is not None:
            values["last_operational_reason"] = last_reason
        await self._conn.execute(
            update(_submission_judgment).where(_submission_judgment.c.id == judgment_id).values(**values)
        )
        await self._insert_judgment_audit(
            judgment_id=judgment_id,
            submission_id=submission_id,
            event_type=OPERATIONAL_HOLD_EVENT,
            from_status=status,
            to_status=status,
            from_verdict=None,
            to_verdict=None,
            message=f"Held for an operator: {reason}",
            contest_start_time=contest_start_time,
        )

    async def record_operational_failure(
        self,
        judgment_id: str,
        *,
        attempt_token: str,
        reason: str,
        max_requeues: int,
        retry_delay_seconds: float,
        contest_start_time: datetime | None = None,
    ) -> Literal["retry", "held"]:
        """Persist bounded recovery state for a Web judgment without assigning a verdict.

        Args:
            judgment_id: Judgment whose current attempt failed operationally.
            attempt_token: Claim held by the failing attempt.
            reason: Low-cardinality machine-readable operational reason.
            max_requeues: Retries allowed after the initial attempt.
            retry_delay_seconds: Minimum delay before another dispatch.
            contest_start_time: Used for audit timestamp_seconds computation.

        Returns:
            ``held`` after exhausting the attempt budget, otherwise ``retry``.

        Raises:
            JudgmentOwnershipLost: If the row is terminal, held, or owned by another attempt.
        """
        await self._conn.rollback()
        claim = AttemptClaim(_submission_judgment, judgment_id, attempt_token)
        row = (
            (
                await self._conn.execute(
                    select(
                        _submission_judgment.c.submission_id,
                        _submission_judgment.c.status,
                        _submission_judgment.c.operational_attempt_count,
                    )
                    .where(
                        self._claim_predicate(claim),
                        _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
                        _submission_judgment.c.held_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            await self._conn.rollback()
            raise JudgmentOwnershipLost(f"Judgment {judgment_id} is no longer owned by this attempt")

        held = is_exhausted(int(row["operational_attempt_count"]), max_requeues)
        if held:
            await self._hold_row(
                judgment_id,
                submission_id=str(row["submission_id"]),
                status=JudgmentStatus(row["status"]),
                reason=RETRY_EXHAUSTED_HOLD_REASON,
                contest_start_time=contest_start_time,
                last_reason=reason,
            )
        else:
            await self._conn.execute(
                update(_submission_judgment)
                .where(self._claim_predicate(claim))
                .values(
                    last_operational_reason=reason,
                    retry_not_before=next_retry_at(_utcnow(), retry_delay_seconds),
                )
            )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)
        return "held" if held else "retry"

    async def hold_exhausted_judgment(
        self,
        judgment_id: str,
        *,
        expected_attempt_token: str | None,
        contest_start_time: datetime | None = None,
    ) -> bool:
        """Hold a non-terminal judgment whose queue claim the reaper gave up on.

        The reaper tombstones the job with the lock token it dropped. The hold is
        applied only while that attempt (or nobody) still owns the row, so a
        newer attempt that legitimately claimed it meanwhile is never held.

        Args:
            judgment_id: Judgment to hold.
            expected_attempt_token: Token of the dropped claim, or ``None`` to skip the check.
            contest_start_time: Used for audit timestamp_seconds computation.

        Returns:
            ``True`` when this call placed the hold.
        """
        await self._conn.rollback()
        conditions = [
            _submission_judgment.c.id == judgment_id,
            _submission_judgment.c.status.in_(JUDGMENT_DISPATCHABLE_STATUSES),
            _submission_judgment.c.held_at.is_(None),
        ]
        if expected_attempt_token is not None:
            conditions.append(
                or_(
                    _submission_judgment.c.attempt_token.is_(None),
                    _submission_judgment.c.attempt_token == expected_attempt_token,
                )
            )
        row = (
            (
                await self._conn.execute(
                    select(_submission_judgment.c.submission_id, _submission_judgment.c.status)
                    .where(*conditions)
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            await self._conn.rollback()
            return False
        await self._hold_row(
            judgment_id,
            submission_id=str(row["submission_id"]),
            status=JudgmentStatus(row["status"]),
            reason=RETRY_EXHAUSTED_HOLD_REASON,
            contest_start_time=contest_start_time,
        )
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)
        return True
