#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build job-local test-case snapshots for tests that fake the judge database."""

from __future__ import annotations

from unittest.mock import AsyncMock

from autojudge.testcase_snapshot import SnapshotCase, TestCaseSnapshot
from shared.enumerations import ProblemValidatorType


def make_snapshot(
    *cases: tuple[str, int, bytes, bytes | None],
    problem_id: str = "problem-1",
    validator_type: ProblemValidatorType = ProblemValidatorType.STANDARD,
) -> TestCaseSnapshot:
    """Return a snapshot of ``(test_case_id, ordinal, input, reference)`` cases."""
    return TestCaseSnapshot(
        problem_id=problem_id,
        validator_type=validator_type,
        artifact_generation=1,
        cases=tuple(SnapshotCase(*case) for case in cases),
    )


def snapshot_db(snapshot: TestCaseSnapshot | None = None) -> AsyncMock:
    """Return an ``AsyncMock`` judge database whose snapshot read returns ``snapshot``."""
    db = AsyncMock()
    db.load_test_case_snapshot = AsyncMock(return_value=snapshot or make_snapshot(("tc-1", 1, b"1\n", b"1\n")))
    return db
