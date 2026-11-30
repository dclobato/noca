#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
autojudge/db/_results.py

Mixin for persisting per-test-case execution results and computing
safety-factor-adjusted profiling limits.
"""

from __future__ import annotations

import math
import uuid

from sqlalchemy import select

from autojudge.db._base import RESULT_VOLATILE_COLUMNS, AttemptClaim, _DatabaseBase, _utcnow
from autojudge.db._judge_diagnostics import standard_case_attempt_insert
from autojudge.runtime_utils import decode_for_text_column
from autojudge.standard_case_attempts import StandardCaseAttempt
from autojudge.types import ProfilingObservedLimits
from shared.db_schema import profiling_case_results as _profiling_case_result
from shared.db_schema import profiling_runs as _profiling_run
from shared.db_schema import submission_judgments as _submission_judgment
from shared.db_schema import submission_test_results as _submission_test_result
from shared.db_schema import test_cases as _test_case
from shared.enumerations import Verdict
from shared.profiling_limits import profiled_time_limit_ms


class _ResultsMixin(_DatabaseBase):
    """Database operations for test result and profiling result persistence."""

    async def insert_test_result(
        self,
        judgment_id: str,
        test_case_id: str,
        verdict: Verdict | None,
        wall_time_ms: int | None,
        memory_kb: int | None,
        exit_code: int | None,
        exit_signal: int | None,
        stdout_excerpt: bytes,
        stderr_excerpt: bytes,
        attempt_token: str | None = None,
        case_attempt: StandardCaseAttempt | None = None,
        internal_failure: bool = False,
        test_case_ordinal: int | None = None,
    ) -> None:
        """
        Persist the result of running one test case, for the owning attempt.

        Written only while this attempt still holds the judgment's claim, and
        tolerant of the attempt replaying its own write. See
        ``_insert_result_row_once``.

        Args:
            judgment_id: UUID of the parent judgment.
            test_case_id: UUID of the test case.
            verdict: Verdict for this test case; ``None`` exactly when
                ``internal_failure`` is set.
            wall_time_ms: Measured wall-clock time in milliseconds.
            memory_kb: Peak memory usage in kilobytes.
            exit_code: Process exit code.
            exit_signal: Fatal signal number when the process was signal-killed.
            stdout_excerpt: First N bytes of stdout (already truncated).
            stderr_excerpt: First N bytes of stderr (already truncated).
            attempt_token: Claim stamped by this attempt's dispatch.
            case_attempt: The case's diagnostics row, written in the same
                transaction and only when the result row is.
            internal_failure: The output checker failed internally on this
                case; the row keeps the contestant's measurements and excerpts.

            test_case_ordinal: The case's ordinal in the job snapshot.

        A result keeps its captured ordinal when its case is deleted.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the judgment.
            RuntimeError: If a committed row for this case holds a different verdict.
        """
        claim = AttemptClaim(_submission_judgment, judgment_id, attempt_token) if attempt_token is not None else None
        live_case_id = await self._lock_claim_then_live_case(claim, _test_case, test_case_id)
        if test_case_ordinal is None and live_case_id is not None:
            test_case_ordinal = await self._conn.scalar(
                select(_test_case.c.ordinal).where(_test_case.c.id == live_case_id)
            )
        if test_case_ordinal is None:
            await self._record_deleted_case_outcome(
                claim, case_attempt, result_table=_submission_test_result, test_case_id=test_case_id
            )
            await self._conn.commit()
            await self._invalidate_history(judgment_id=judgment_id)
            return
        inserted = await self._insert_result_row_once(
            _submission_test_result,
            values={
                "id": str(uuid.uuid4()),
                "judgment_id": judgment_id,
                "test_case_id": live_case_id,
                "test_case_ordinal": test_case_ordinal,
                "verdict": verdict,
                "wall_time_ms": wall_time_ms,
                "memory_kb": memory_kb,
                "exit_code": exit_code,
                "exit_signal": exit_signal,
                "stdout_excerpt": decode_for_text_column(stdout_excerpt),
                "stderr_excerpt": decode_for_text_column(stderr_excerpt),
                "internal_failure": internal_failure,
                "created_at": _utcnow(),
            },
            index_elements=("judgment_id", "test_case_ordinal"),
            # The case is already part of the key here, so only the outcome is
            # left to disagree about.
            identity_columns=("verdict", "internal_failure"),
            volatile_columns=RESULT_VOLATILE_COLUMNS,
            claim=claim,
        )
        if inserted and case_attempt is not None:
            await self._conn.execute(standard_case_attempt_insert(case_attempt))
        await self._conn.commit()
        await self._invalidate_history(judgment_id=judgment_id)

    async def insert_profiling_case_result(
        self,
        profiling_run_id: str,
        test_case_id: str,
        ordinal: int,
        verdict: Verdict | None,
        total_wall_time_ms: int | None,
        peak_memory_kb: int | None,
        peak_output_bytes: int | None,
        peak_pids: int | None,
        exit_code: int | None,
        attempt_token: str | None = None,
        stdout_excerpt: bytes = b"",
        stderr_excerpt: bytes = b"",
        internal_failure: bool = False,
    ) -> None:
        """
        Persist the aggregated result of profiling one test case.

        The table carries no unique key, so a stale attempt's late row would not
        collide with anything — it would simply interleave with the new owner's
        rows and skew the computed limits. The claim is what stops it.

        Args:
            profiling_run_id: UUID of the parent profiling run.
            test_case_id: UUID of the test case.
            ordinal: 1-based test case ordinal.
            verdict: Verdict from the profiling execution; ``None`` exactly when
                ``internal_failure`` is set.
            total_wall_time_ms: Sum of wall time across repetitions.
            peak_memory_kb: Peak memory across repetitions.
            peak_output_bytes: Peak output size across repetitions.
            peak_pids: Peak PID count across repetitions.
            exit_code: Process exit code.
            attempt_token: Claim stamped by this attempt's dispatch.
            stdout_excerpt: Bounded stdout of the last repetition.
            stderr_excerpt: Bounded stderr.
            internal_failure: The output checker failed internally on this case.

        A case deleted since the job's snapshot gets no row, as its ``ON DELETE
        CASCADE`` would have removed one written earlier.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the run.
        """
        claim = AttemptClaim(_profiling_run, profiling_run_id, attempt_token) if attempt_token is not None else None
        if await self._lock_claim_then_live_case(claim, _test_case, test_case_id) is None:
            await self._record_deleted_case_outcome(
                claim, None, result_table=_profiling_case_result, test_case_id=test_case_id
            )
            await self._conn.commit()
            return
        await self._insert_claimed_row(
            _profiling_case_result,
            values={
                "id": str(uuid.uuid4()),
                "profiling_run_id": profiling_run_id,
                "test_case_id": test_case_id,
                "ordinal": ordinal,
                "total_wall_time_ms": total_wall_time_ms,
                "peak_memory_kb": peak_memory_kb,
                "peak_output_bytes": peak_output_bytes,
                "peak_pids": peak_pids,
                "verdict": verdict,
                "exit_code": exit_code,
                "stdout_excerpt": decode_for_text_column(stdout_excerpt),
                "stderr_excerpt": decode_for_text_column(stderr_excerpt),
                "internal_failure": internal_failure,
                "created_at": _utcnow(),
            },
            claim=claim,
        )
        await self._conn.commit()

    @staticmethod
    def compute_profiled_limits(
        *,
        safety_factor: float,
        time_limit_ms: int,
        repetitions: int,
        memory_limit_kb: int,
        pids_limit: int,
        output_limit_in_bytes: int,
        pids_floor: int = 1,
    ) -> ProfilingObservedLimits:
        """
        Apply the safety factor with ceil rounding to all observed peaks.

        Time is the one observation that is a *sum* rather than a peak: it is
        accumulated across the run's repetitions, while the stored limit is the
        mean for a single run. ``profiled_time_limit_ms`` does that division
        inside the same rounding, so the two roundings never compound.

        Args:
            safety_factor: Multiplier applied to all resource peaks.
            time_limit_ms: Observed wall time summed over the run's repetitions.
            repetitions: Repetitions the wall time was summed across.
            memory_limit_kb: Observed peak memory in kilobytes.
            pids_limit: Observed peak PID count.
            output_limit_in_bytes: Observed peak output size in bytes.
            pids_floor: Minimum allowed pids_limit after scaling.

        Returns:
            ProfilingObservedLimits with safety-factor-adjusted values.
        """
        return ProfilingObservedLimits(
            time_limit_ms=profiled_time_limit_ms(
                safety_factor=safety_factor,
                total_wall_time_ms=time_limit_ms,
                repetitions=repetitions,
            ),
            memory_limit_kb=max(1, math.ceil(safety_factor * memory_limit_kb)),
            pids_limit=max(pids_floor, math.ceil(safety_factor * pids_limit)),
            output_limit_in_bytes=max(1, math.ceil(safety_factor * output_limit_in_bytes)),
        )
