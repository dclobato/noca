#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena downloads and exports carry a checker case's reference output only when it has one."""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena.config import settings
from arena.routes import admin_problem_tc
from arena.services import admin_problem_io_service
from arena.services.problem_tc_export_service import build_sample_testcases_zip
from shared.enumerations import ProblemValidatorType
from shared.services.testcase_files import (
    delete_all_testcase_files,
    get_testcase_path,
    save_testcase_files,
    save_testcase_reference,
)


@pytest.fixture
def root() -> Path:
    """The configured Arena test-case root; the route reads it and it cannot be patched."""
    return Path(settings.PROBLEM_TESTCASE_DIR)


@pytest.fixture
def problem_id(root: Path) -> Iterator[str]:
    """A fresh problem directory, removed afterwards."""
    value = str(uuid.uuid4())
    yield value
    delete_all_testcase_files(value, root)


def _cases(problem_id: str, root: Path) -> list[SimpleNamespace]:
    """Three checker cases: present, absent, and empty references."""
    stored = ("olá\n".encode(), None, b"")
    cases = []
    for ordinal, output in enumerate(stored, start=1):
        _in_size, out_size = save_testcase_files(problem_id, ordinal, f"{ordinal}\n".encode(), b"example\n", root)
        size = save_testcase_reference(problem_id, ordinal, output, root) if output is not None else None
        cases.append(
            SimpleNamespace(
                id=f"tc-{ordinal}",
                ordinal=ordinal,
                is_sample=True,
                output_size_bytes=out_size,
                reference_size_bytes=size,
                explanation=None,
            )
        )
    return cases


@pytest.mark.parametrize("ordinal,expected", [(1, "olá\n".encode()), (2, None), (3, b"")])
async def test_download_includes_optional_private_reference(
    problem_id: str, root: Path, monkeypatch: pytest.MonkeyPatch, ordinal: int, expected: bytes | None
) -> None:
    cases = _cases(problem_id, root)
    problem = SimpleNamespace(id=problem_id, validator_type=ProblemValidatorType.OUTPUT_CHECKER)

    async def _problem(*_args: object) -> SimpleNamespace:
        return problem

    async def _testcase(_session: object, tc_id: str, *, problem_id: str) -> SimpleNamespace:
        return next(case for case in cases if case.id == tc_id)

    monkeypatch.setattr(admin_problem_tc, "_get_problem_or_403", _problem)
    monkeypatch.setattr(admin_problem_tc.admin_problem_tc_service, "get_testcase", _testcase)

    response = await admin_problem_tc.admin_problem_tc_download(
        None,  # type: ignore[arg-type]
        problem_id,
        f"tc-{ordinal}",
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )

    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        assert archive.read("out/0001.out") == b"example\n"
        ref = "reference/0001.ref"
        if expected is None:
            assert ref not in archive.namelist()
        else:
            assert archive.read(ref) == expected


def test_the_sample_archive_excludes_private_references(problem_id: str, root: Path) -> None:
    data = build_sample_testcases_zip(problem_id, _cases(problem_id, root), root, checker=True)  # type: ignore[arg-type]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert set(archive.namelist()) == {
            f"{directory}/{ordinal:04d}.{ext}"
            for ordinal in (1, 2, 3)
            for directory, ext in (("in", "in"), ("out", "out"))
        }
        assert archive.read("out/0001.out") == b"example\n"


def test_the_package_projection_follows_each_cases_reference(problem_id: str, root: Path) -> None:
    """``_to_package`` gives an absent reference no path, so the writer never looks for it."""
    problem = SimpleNamespace(
        id=problem_id,
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
        test_cases=_cases(problem_id, root),
        custom_validator=None,
        problem_image_base64=None,
        title="Checker",
        author_is_owner=True,
        author=None,
        notes=None,
        source=None,
        license=None,
        hide_author_show_source=False,
        statement_language=None,
        expected_difficulty=None,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        categories=[],
        collection=None,
        problem_image_caption=None,
        editorial_release_policy=None,
        sample_interactions=[],
        problem_statement="# Checker\n",
        editorial=None,
    )

    package = admin_problem_io_service._to_package(problem, "Owner", root)  # type: ignore[arg-type]

    assert [case.reference_path for case in package.test_cases] == [
        get_testcase_path(problem_id, 1, "ref", root),
        None,
        get_testcase_path(problem_id, 3, "ref", root),
    ]
