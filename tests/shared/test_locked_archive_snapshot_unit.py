#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Unit tests for locked archive snapshot helpers and dot-prefixed cleanup."""

from __future__ import annotations

import os
import time
from pathlib import Path

from scripts.web.cleanup_problem_files import _scan_orphaned_testcase_dirs
from shared.services import testcase_files
from shared.services.locked_archive_snapshot import (
    EXPORT_SNAPSHOTS_DIRNAME,
    _materialize_snapshot_files,
    _prune_stale_snapshots,
)
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy


def test_cleanup_skips_dot_prefixed_internal_directories(tmp_path: Path) -> None:
    """Dot-prefixed internal directories (.noca-import-journals, .noca-export-snapshots) are ignored."""
    tc_root = tmp_path / "contest"
    tc_root.mkdir()
    (tc_root / ".noca-import-journals").mkdir()
    (tc_root / EXPORT_SNAPSHOTS_DIRNAME).mkdir()
    orphan = tc_root / "00000000-0000-0000-0000-000000000001"
    orphan.mkdir()
    known = tc_root / "00000000-0000-0000-0000-000000000002"
    known.mkdir()

    orphans = _scan_orphaned_testcase_dirs(tc_root, {known.name}, dry_run=False)

    assert orphans == [orphan]
    assert not orphan.exists()
    assert known.is_dir()
    assert (tc_root / ".noca-import-journals").is_dir()
    assert (tc_root / EXPORT_SNAPSHOTS_DIRNAME).is_dir()


def test_web_statement_copy_does_not_poison_hardlink_cache(tmp_path: Path) -> None:
    """Copying a Web statement across mounts must never record testcase_dir in _NO_HARDLINK_ROOTS."""
    tc_root = tmp_path / "testcases"
    stmt_root = tmp_path / "statements"
    tc_root.mkdir()
    stmt_root.mkdir()
    problem_id = "prob-stmt-1"
    prob_dir = tc_root / problem_id
    prob_dir.mkdir()
    (prob_dir / "001.in").write_bytes(b"1 2\n")
    (prob_dir / "001.out").write_bytes(b"3\n")
    (stmt_root / f"{problem_id}-statement.md").write_text("# Statement\n", encoding="utf-8")

    before = set(testcase_files._NO_HARDLINK_ROOTS)
    snapshot_dir, descriptors, statement_path = _materialize_snapshot_files(
        problem_id=problem_id,
        testcase_dir=tc_root,
        statement_dir=stmt_root,
        output_policy=TestCaseOutputPolicy.REQUIRED,
        raw_cases=[(1, "explain")],
    )
    try:
        assert str(tc_root) not in testcase_files._NO_HARDLINK_ROOTS
        assert before == testcase_files._NO_HARDLINK_ROOTS
        assert statement_path is not None and statement_path.read_text(encoding="utf-8") == "# Statement\n"
        assert len(descriptors) == 1
        assert descriptors[0].input_path is not None and descriptors[0].input_path.read_bytes() == b"1 2\n"
        # Statement was copied (distinct inode), while test-case input was hard-linked (same inode).
        assert statement_path.stat().st_ino != (stmt_root / f"{problem_id}-statement.md").stat().st_ino
        assert descriptors[0].input_path.stat().st_ino == (prob_dir / "001.in").stat().st_ino
    finally:
        import shutil

        shutil.rmtree(snapshot_dir, ignore_errors=True)


def test_prune_stale_snapshots_removes_old_and_keeps_recent(tmp_path: Path) -> None:
    """Orphaned snapshot directories older than 1 hour are pruned; fresh ones survive."""
    root = tmp_path / EXPORT_SNAPSHOTS_DIRNAME
    root.mkdir()
    stale = root / "snap-old"
    stale.mkdir()
    old_mtime = time.time() - 7200
    os.utime(stale, (old_mtime, old_mtime))

    fresh = root / "snap-fresh"
    fresh.mkdir()

    _prune_stale_snapshots(root)

    assert not stale.exists()
    assert fresh.is_dir()
