#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Persist output-checker attempts with last-case retention (#8).

Each owner -- Contest judgment, Arena judgment, solution-test run, profiling run --
keeps the checker attempts of its last executed case only, at most two rows:

* attempt 1 deletes every earlier row of the owner, which clears the previous
  case when judging moved on;
* attempt 2 deletes only an existing attempt-2 row, so a recovered duplicate
  write replaces itself instead of failing.

The owner row is locked under this attempt's claim (``FOR UPDATE``) before the
delete and held until the commit: a stale attempt must not drop the rows of the
attempt that took its owner over, and a takeover's claim waits for this write to
finish instead of interleaving with it. Bounded excerpts are decoded as
UTF-8 with replacement and stripped of NUL by ``decode_for_text_column``, after
the byte caps the runner applied.
"""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import Table, delete, select

from autojudge.checker_case import CheckerAttemptRecord
from autojudge.db._base import AttemptClaim, _DatabaseBase, _utcnow
from autojudge.runtime_utils import decode_for_text_column
from autojudge.types import JudgmentOwnershipLost
from shared.db_schema import (
    arena_submission_judgments,
    arena_submission_output_checker_attempts,
    profiling_output_checker_attempts,
    profiling_runs,
    solution_test_output_checker_attempts,
    solution_test_runs,
    submission_judgments,
    submission_output_checker_attempts,
)

CheckerAttemptTarget = Literal["contest", "arena", "solution_test", "profiling"]

# target -> (attempt table, owner column, owner table)
_TARGETS: dict[str, tuple[Table, str, Table]] = {
    "contest": (submission_output_checker_attempts, "judgment_id", submission_judgments),
    "arena": (arena_submission_output_checker_attempts, "judgment_id", arena_submission_judgments),
    "solution_test": (solution_test_output_checker_attempts, "solution_test_run_id", solution_test_runs),
    "profiling": (profiling_output_checker_attempts, "profiling_run_id", profiling_runs),
}


class _OutputCheckerAttemptsMixin(_DatabaseBase):
    """Write one owner's output-checker attempt rows."""

    async def record_output_checker_attempt(
        self,
        record: CheckerAttemptRecord,
        *,
        target: CheckerAttemptTarget,
        owner_id: str,
        attempt_token: str | None,
    ) -> None:
        """Persist and commit one checker attempt while this attempt owns the run.

        Args:
            record: The attempt to store.
            target: Which owner family the attempt belongs to.
            owner_id: The owning judgment or run.
            attempt_token: This dispatch's claim; ``None`` skips the check.

        Raises:
            JudgmentOwnershipLost: If another attempt has claimed the owner.
        """
        table, owner_column, owner_table = _TARGETS[target]
        if (
            attempt_token is not None
            and (
                await self._conn.execute(
                    select(owner_table.c.id)
                    .where(self._claim_predicate(AttemptClaim(owner_table, owner_id, attempt_token)))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            is None
        ):
            await self._conn.rollback()
            raise JudgmentOwnershipLost(
                f"Discarded output-checker attempt {record.attempt_number} for {target} {owner_id}: "
                "it was claimed by another attempt"
            )
        delete_where = table.c[owner_column] == owner_id
        if record.attempt_number != 1:
            delete_where = delete_where & (table.c.attempt_number == record.attempt_number)
        await self._conn.execute(delete(table).where(delete_where))
        result = record.result
        classification = result.classification
        await self._conn.execute(
            table.insert().values(
                {
                    "id": str(uuid.uuid4()),
                    owner_column: owner_id,
                    "test_case_ordinal": record.test_case_ordinal,
                    "attempt_number": record.attempt_number,
                    "exit_code": result.exit_code,
                    "exit_signal": result.exit_signal,
                    "wall_time_ms": result.wall_time_ms,
                    "memory_kb": result.memory_kb,
                    "stdout_bytes": result.stdout_bytes,
                    "stdout_excerpt": decode_for_text_column(result.stdout_excerpt),
                    "stdout_truncated": result.stdout_truncated,
                    "stderr_excerpt": decode_for_text_column(result.stderr_excerpt),
                    "checker_verdict": classification.verdict.value if classification.verdict is not None else None,
                    "failure_reason": (
                        classification.failure_reason.value if classification.failure_reason is not None else None
                    ),
                    "created_at": _utcnow(),
                }
            )
        )
        await self._conn.commit()
        if target == "contest":
            await self._invalidate_history(judgment_id=owner_id)
