#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The edit-journal fence, without a database: every doubt must fail closed."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import autojudge.db._problem as problem_module
import shared.services.problem_package.publication_fence as fence_module
from shared.services.problem_package.journal import JOURNAL_VERSION, journal_root_for
from shared.services.problem_package.publication_fence import unresolved_publication
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy

PROBLEM = "problem-1"


def _journal(root: Path, name: str, payload: dict[str, object] | str) -> Path:
    path = journal_root_for(root) / f"{name}.journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def _edit(problem_id: str = PROBLEM, state: str = "promoted", kind: str = "edit") -> dict[str, object]:
    return {
        "version": JOURNAL_VERSION,
        "problem_id": problem_id,
        "domain": "contest",
        "state": state,
        "kind": kind,
        "expected_generation": 2,
        "entries": [],
    }


def test_no_journal_directory_leaves_the_problem_readable(tmp_path: Path) -> None:
    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) is None


@pytest.mark.parametrize("state", ["staged", "promoting", "promoted"])
def test_an_unfinished_edit_journal_fences_its_problem(tmp_path: Path, state: str) -> None:
    path = _journal(tmp_path, "a", _edit(state=state))

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) == path


@pytest.mark.parametrize(
    "payload",
    [_edit(state="committed"), _edit(problem_id="other"), _edit(kind="import")],
    ids=["committed", "other-problem", "import"],
)
def test_resolved_or_unrelated_journals_do_not_fence(tmp_path: Path, payload: dict[str, object]) -> None:
    if payload["kind"] == "import":
        payload = {**payload, "expected_generation": None}
    _journal(tmp_path, "a", payload)

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) is None


def test_a_corrupt_journal_fences_every_problem_of_the_domain(tmp_path: Path) -> None:
    path = _journal(tmp_path, "a", "{not json")

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) == path
    assert unresolved_publication(journal_root_for(tmp_path), "another-problem") == path


def test_an_unreadable_journal_naming_a_problem_fences_only_that_problem(tmp_path: Path) -> None:
    path = _journal(tmp_path, "a", {**_edit(), "version": 999})

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) == path
    assert unresolved_publication(journal_root_for(tmp_path), "another-problem") is None


def test_a_journal_cleared_after_the_listing_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _journal(tmp_path, "a", _edit())

    def vanish(candidate: Path) -> None:
        candidate.unlink()
        return None

    monkeypatch.setattr(fence_module, "read_journal", vanish)

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) is None
    assert not path.exists()


# ---------------------------------------------------------------------------
# Filesystem errors while discovering journals
# ---------------------------------------------------------------------------


def test_a_journal_directory_that_cannot_be_listed_fences_every_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = journal_root_for(tmp_path)
    root.mkdir(parents=True)

    def denied(path: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(fence_module.os, "scandir", denied)

    assert unresolved_publication(root, PROBLEM) == root
    assert unresolved_publication(root, "another-problem") == root


def test_an_unreadable_journal_whose_existence_cannot_be_checked_fences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _journal(tmp_path, "a", "{not json")
    original = fence_module.os.lstat

    def denied(candidate: object) -> os.stat_result:
        if Path(str(candidate)) == path:
            raise PermissionError(13, "Permission denied", str(candidate))
        return original(candidate)

    monkeypatch.setattr(fence_module.os, "lstat", denied)

    assert unresolved_publication(journal_root_for(tmp_path), PROBLEM) == path


def test_a_fenced_read_never_opens_the_test_case_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal_root_for(tmp_path).mkdir(parents=True)

    def denied(path: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    def must_not_read(*args: object) -> None:
        raise AssertionError("test-case files were read behind an unresolved fence")

    monkeypatch.setattr(fence_module.os, "scandir", denied)
    monkeypatch.setattr(problem_module, "read_snapshot_files", must_not_read)

    assert problem_module._fenced_read(PROBLEM, tmp_path, [], TestCaseOutputPolicy.REQUIRED) == journal_root_for(
        tmp_path
    )
