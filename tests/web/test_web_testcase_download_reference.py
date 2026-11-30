#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The Web single-case download keeps a checker case's absent and empty references apart.

An absent reference must not come back as a present empty ``output.txt``: uploading
the downloaded ZIP again would then turn "no reference" into "empty reference".
"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest

from shared.enumerations import ProblemValidatorType
from shared.services.testcase_files import delete_all_testcase_files, save_testcase_files, save_testcase_reference
from web.config import settings
from web.routes import contest_admin_problem_tc


@pytest.fixture
def problem_id() -> Iterator[str]:
    """A fresh problem directory under the configured test-case root, removed afterwards."""
    value = str(uuid.uuid4())
    yield value
    delete_all_testcase_files(value, settings.PROBLEM_TESTCASE_DIR)


@pytest.mark.parametrize(
    "strategy,stored_output,size,expected",
    [
        (ProblemValidatorType.OUTPUT_CHECKER, None, None, None),
        (ProblemValidatorType.OUTPUT_CHECKER, b"", 0, b""),
        (ProblemValidatorType.OUTPUT_CHECKER, "olá\n".encode(), 5, "olá\n".encode()),
        (ProblemValidatorType.STANDARD, b"4\n", 2, b"4\n"),
        (ProblemValidatorType.INTERACTIVE, None, None, None),
    ],
)
async def test_download_ships_output_txt_only_when_the_case_has_one(
    problem_id: str,
    monkeypatch: pytest.MonkeyPatch,
    strategy: ProblemValidatorType,
    stored_output: bytes | None,
    size: int | None,
    expected: bytes | None,
) -> None:
    checker = strategy is ProblemValidatorType.OUTPUT_CHECKER
    output = b"example\n" if checker else stored_output
    save_testcase_files(problem_id, 1, b"2 2\n", output, settings.PROBLEM_TESTCASE_DIR)
    if checker and stored_output is not None:
        save_testcase_reference(problem_id, 1, stored_output, settings.PROBLEM_TESTCASE_DIR)
    test_case = SimpleNamespace(id="tc-1", ordinal=1, is_sample=checker, reference_size_bytes=size, explanation=None)
    problem = SimpleNamespace(id=problem_id, validator_type=strategy, test_cases=[test_case])

    async def _problem(*_args: object) -> SimpleNamespace:
        return problem

    monkeypatch.setattr(contest_admin_problem_tc, "get_problem_in_contest", _problem)
    lock = AsyncMock()
    monkeypatch.setattr(contest_admin_problem_tc, "lock_web_problem_data", lock)
    ctx = SimpleNamespace(session=None, contest=SimpleNamespace(id="contest"), actor=None)

    response = await contest_admin_problem_tc.download_test_case(None, problem_id, "tc-1", ctx)  # type: ignore[arg-type]

    lock.assert_awaited_once_with(ctx.session, ctx.contest, problem_id, recheck=ANY)
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        assert archive.read("in/0001.in" if checker else "input.txt") == b"2 2\n"
        if checker:
            assert archive.read("out/0001.out") == b"example\n"
        member = "reference/0001.ref" if checker else "output.txt"
        if expected is None:
            assert member not in archive.namelist()
        else:
            assert archive.read(member) == expected
