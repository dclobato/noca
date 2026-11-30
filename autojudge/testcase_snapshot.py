#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The job-local copy of one problem's published test cases.

A job reads its problem's cases once, when it is dispatched, and judges every
case from that in-memory copy. An administrator edit published while the job runs
therefore cannot change what the job sees, and the copy is gone when the job ends:
nothing here caches it, and no revision is persisted.

This module holds the filesystem half only: the data model and the file reader.
:mod:`shared.services.problem_package.publication_fence` decides whether a problem's directory may be read
at all, and :meth:`autojudge.db._problem._ProblemMixin.load_test_case_snapshot`
supplies the row lock that makes the rows and files one version.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from autojudge.types import CustomValidatorDispatchState
from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.testcase_files import get_problem_testcase_dir
from shared.tc_zip import normalize_testcase_bytes

logger = logging.getLogger(__name__)

#: The identity domains whose test cases a job can read.
TestCaseDomain = Literal["contest", "arena"]

#: Most bytes read from one test-case file.
TEST_FILE_MAX_BYTES = 256 * 1024 * 1024  # 256 MB


class TestCaseDataError(ValueError):
    """The published rows and files of a problem are missing or disagree."""

    __test__ = False  # A domain error, not a pytest test class.


@dataclass(frozen=True, slots=True)
class SnapshotRow:
    """One committed test-case row, as the snapshot reads it under its lock.

    Attributes:
        test_case_id: The row's primary key.
        ordinal: The row's 1-based ordinal, which names its files.
        output_size_bytes: Stored ``.out`` size.
        reference_size_bytes: Stored checker ``.ref`` size, or ``None`` when absent.
    """

    test_case_id: str
    ordinal: int
    output_size_bytes: int | None
    reference_size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class SnapshotCase:
    """One test case of a job-local copy.

    Attributes:
        test_case_id: The row this case was read from.
        ordinal: The row's ordinal.
        input_data: The input bytes, LF-normalized as every write stores them.
        reference_output: Standard ``.out`` or checker ``.ref`` bytes, or ``None`` when the case has
            none: always ``None`` for an interactive problem, and ``None`` for a
            checker case configured without a reference. An empty file is ``b""``.
    """

    test_case_id: str
    ordinal: int
    input_data: bytes
    reference_output: bytes | None

    @property
    def expected_output(self) -> bytes:
        """Return the expected output a standard comparison needs.

        Raises:
            TestCaseDataError: If the case has no ``.out``. A standard problem
                always has one, so this means the caller judged a problem whose
                strategy does not compare against an expected output.
        """
        if self.reference_output is None:
            raise TestCaseDataError(f"Test case {self.ordinal:03d} has no expected output to compare against.")
        return self.reference_output


@dataclass(frozen=True, slots=True)
class TestCaseSnapshot:
    """Every published test case of one problem, read as one version.

    Attributes:
        problem_id: The problem the cases belong to.
        validator_type: The stored strategy, read under the same lock.
        artifact_generation: The problem's artifact generation at read time.
        cases: The cases, ordered by ordinal.
    """

    __test__ = False  # A domain record, not a pytest test class.

    problem_id: str
    validator_type: ProblemValidatorType
    artifact_generation: int
    cases: tuple[SnapshotCase, ...]
    validator: CustomValidatorDispatchState | None = None

    @property
    def inputs(self) -> list[tuple[int, bytes]]:
        """Return ``(ordinal, input)`` pairs, the shape the interactive runner takes."""
        return [(case.ordinal, case.input_data) for case in self.cases]


def _read_capped(path: Path, limit: int) -> bytes:
    """Read at most ``limit`` bytes of ``path``."""
    with path.open("rb") as stream:
        return stream.read(limit)


def _read_reference(path: Path, row: SnapshotRow) -> bytes | None:
    """Read an optional reference exactly as stored, checking it against its row.

    Raises:
        TestCaseDataError: If presence or size disagrees with the row, or the file
            exceeds the read cap. The bytes are opaque reference text, so they are
            never normalized or truncated.
    """
    if row.reference_size_bytes is None:
        if path.exists():
            raise TestCaseDataError(f"Test case {row.ordinal:03d} has a reference file its row says it does not have.")
        return None
    try:
        data = _read_capped(path, TEST_FILE_MAX_BYTES + 1)
    except FileNotFoundError as exc:
        raise TestCaseDataError(f"Configured reference file of test case {row.ordinal:03d} is missing.") from exc
    if len(data) > TEST_FILE_MAX_BYTES:
        raise TestCaseDataError(f"Reference file of test case {row.ordinal:03d} exceeds {TEST_FILE_MAX_BYTES} bytes.")
    if len(data) != row.reference_size_bytes:
        raise TestCaseDataError(
            f"Reference file of test case {row.ordinal:03d} holds {len(data)} bytes, "
            f"but its row records {row.reference_size_bytes}."
        )
    return data


def read_snapshot_files(
    problem_id: str,
    testcase_dir: Path,
    rows: Sequence[SnapshotRow],
    policy: TestCaseOutputPolicy,
) -> tuple[SnapshotCase, ...]:
    """Read the files of every committed row, the rows being the authority.

    Blocking filesystem work only; the caller runs it in a thread while it holds
    the problem row lock. A file with no row is left unread: the editor always
    publishes a complete directory, so such a file can only be debris.

    Args:
        problem_id: The problem whose directory to read.
        testcase_dir: The domain's test-case root.
        rows: The committed rows, ordered by ordinal.
        policy: The stored strategy's ``.out`` policy.

    Returns:
        The cases, in the order of ``rows``.

    Raises:
        TestCaseDataError: If there are no rows, the directory or an ``.in`` is
            missing, a required ``.out`` is missing, or an optional ``.ref``
            disagrees with its row.
    """
    if not rows:
        raise TestCaseDataError(f"Problem '{problem_id}' has no test cases. Has this problem been uploaded?")
    problem_dir = get_problem_testcase_dir(problem_id, testcase_dir)
    if not problem_dir.is_dir():
        raise TestCaseDataError(f"Test case directory not found: {problem_dir}. Has this problem been uploaded?")

    cases: list[SnapshotCase] = []
    for row in rows:
        in_path = problem_dir / f"{row.ordinal:03d}.in"
        out_path = problem_dir / f"{row.ordinal:03d}.out"
        try:
            input_data = normalize_testcase_bytes(_read_capped(in_path, TEST_FILE_MAX_BYTES))
        except FileNotFoundError as exc:
            raise TestCaseDataError(f"Input file of test case {row.ordinal:03d} is missing: {in_path}") from exc
        reference: bytes | None = None
        if policy is TestCaseOutputPolicy.REQUIRED:
            try:
                reference = normalize_testcase_bytes(_read_capped(out_path, TEST_FILE_MAX_BYTES))
            except FileNotFoundError as exc:
                raise TestCaseDataError(
                    f"Missing expected output file for test case {row.ordinal:03d}: {out_path} does not exist."
                ) from exc
        elif policy is TestCaseOutputPolicy.OPTIONAL:
            reference = _read_reference(problem_dir / f"{row.ordinal:03d}.ref", row)
        cases.append(SnapshotCase(row.test_case_id, row.ordinal, input_data, reference))

    if logger.isEnabledFor(logging.DEBUG):
        expected = {f"{row.ordinal:03d}.{ext}" for row in rows for ext in ("in", "out", "ref")}
        strays = sorted(set(os.listdir(problem_dir)) - expected)
        if strays:
            logger.debug("Ignoring %d test-case file(s) with no row in %s: %s", len(strays), problem_dir, strays)
    return tuple(cases)
