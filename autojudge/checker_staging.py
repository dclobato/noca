#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The ``/data`` file set an output checker receives for one test case.

Only the payload lives here. Resetting ``/data``, copying the archive into the
checker container, retrying a failed copy, and turning the checker's exit code
into a verdict belong to :mod:`autojudge.checker_runner` (#381).

The reference output is staged byte for byte as the snapshot holds it, and only
when the case has one. An absent ``reference.out`` is a valid configuration, not a
staging failure: a checker that needs the file detects its absence and exits with
code 3, which the runner reports as a contract failure without a retry.
"""

from __future__ import annotations

import io
import tarfile

from autojudge.testcase_snapshot import SnapshotCase

#: Directory the archive members live under; the runner extracts it at ``/``.
CHECKER_DATA_DIR = "data"
TESTCASE_INPUT_NAME = "testcase.in"
CONTESTANT_OUTPUT_NAME = "contestant.out"
REFERENCE_OUTPUT_NAME = "reference.out"
#: The checker runs as isolate's unprivileged box user and may modify its
#: private copies and create temporary files under ``/data``, so the directory and
#: files are writable by anyone inside the container. The bytes are never changed.
DATA_DIRECTORY_MODE = 0o777
DATA_FILE_MODE = 0o666


def checker_data_files(case: SnapshotCase, contestant_output: bytes) -> dict[str, bytes]:
    """Return the checker's input files for one case, keyed by file name.

    Args:
        case: The case from the job's snapshot.
        contestant_output: The contestant's captured standard output.

    Returns:
        ``testcase.in`` and ``contestant.out`` always, even when empty, and
        ``reference.out`` only when the case has a reference. An empty reference
        is staged as an empty file, never dropped.
    """
    files = {
        TESTCASE_INPUT_NAME: case.input_data,
        CONTESTANT_OUTPUT_NAME: contestant_output,
    }
    if case.reference_output is not None:
        files[REFERENCE_OUTPUT_NAME] = case.reference_output
    return files


def build_checker_data_archive(case: SnapshotCase, contestant_output: bytes) -> bytes:
    """Return an uncompressed tar of :func:`checker_data_files` under ``data/``.

    Args:
        case: The case from the job's snapshot.
        contestant_output: The contestant's captured standard output.

    Returns:
        The archive bytes, ready for ``put_archive`` at ``/``.
    """
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directory = tarfile.TarInfo(name=CHECKER_DATA_DIR)
        directory.type = tarfile.DIRTYPE
        directory.mode = DATA_DIRECTORY_MODE
        archive.addfile(directory)
        for name, content in checker_data_files(case, contestant_output).items():
            info = tarfile.TarInfo(name=f"{CHECKER_DATA_DIR}/{name}")
            info.size = len(content)
            info.mode = DATA_FILE_MODE
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()
