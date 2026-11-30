#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Bounded text previews of test-case files that keep absent and empty apart.

An output checker's reference output may be missing (the checker needs none) or
present and empty, and the two mean different things to the checker. These
reads observe presence and size **on the opened file**, never from a database
column, and read only a prefix, so a page showing a reference never loads a
whole file however large it is.

The prefix is cut at a UTF-8 character boundary: an incomplete trailing
sequence is dropped rather than shown as U+FFFD, and the caller is told the
text was truncated so it can offer the full download.

These are page reads: unlocked, like every other read a page render does. The
download routes that publish whole files read under the problem lock instead
(:mod:`shared.services.locked_testcase_reads`).
"""

from __future__ import annotations

import codecs
import os
from dataclasses import dataclass
from pathlib import Path

from shared.services.testcase_files import get_testcase_path

#: Bytes of a reference output (or checker sample input) shown on the owner
#: edit page and on the public checker sample cards.
TEXT_PREVIEW_MAX_BYTES = 4096

#: Bytes shown in one cell of the owner's test-case list.
LIST_PREVIEW_MAX_BYTES = 80


@dataclass(frozen=True, slots=True)
class TextPreview:
    """A bounded, decoded view of one test-case file.

    Attributes:
        present: Whether the file exists.
        text: The decoded prefix; empty when the file is absent or empty.
        truncated: Whether the file holds more than the prefix shows.
        size: The file's size in bytes, or ``None`` when it is absent.
    """

    present: bool
    text: str
    truncated: bool
    size: int | None

    @property
    def is_empty(self) -> bool:
        """Return whether the file exists and holds zero bytes."""
        return self.present and self.size == 0


ABSENT_PREVIEW = TextPreview(present=False, text="", truncated=False, size=None)


@dataclass(frozen=True, slots=True)
class CheckerRowPreview:
    """What one checker case's list row shows.

    Attributes:
        input_preview: The decoded input prefix.
        reference: The reference output's presence, size and prefix.
    """

    input_preview: str
    reference: TextPreview
    output: TextPreview = ABSENT_PREVIEW


def decode_prefix(data: bytes, *, truncated: bool) -> str:
    """Decode a file prefix without inventing a character at the cut.

    Args:
        data: The bytes read.
        truncated: Whether the file continues past ``data``. Only then can the
            last bytes be an incomplete sequence that the next byte completes;
            they are dropped. Invalid bytes elsewhere are replaced, as every
            existing preview does.

    Returns:
        str: The decoded text.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return decoder.decode(data, final=not truncated)


def read_file_text_preview(path: Path, max_bytes: int) -> TextPreview:
    """Read a bounded preview of one file.

    Args:
        path: The file, already validated against its root.
        max_bytes: Upper bound on the bytes read; must be positive.

    Returns:
        TextPreview: The observed presence, size and decoded prefix.
    """
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    try:
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            data = handle.read(max_bytes)
    except FileNotFoundError:
        return ABSENT_PREVIEW
    truncated = size > len(data)
    return TextPreview(present=True, text=decode_prefix(data, truncated=truncated), truncated=truncated, size=size)


def read_testcase_text_preview(
    problem_id: str,
    ordinal: int,
    ext: str,
    testcase_dir: Path,
    max_bytes: int = TEXT_PREVIEW_MAX_BYTES,
) -> TextPreview:
    """Read a bounded preview of one test-case file.

    Args:
        problem_id: Owning problem id.
        ordinal: 1-based test-case ordinal.
        ext: ``"in"`` or ``"out"``.
        testcase_dir: Domain-specific test-case root.
        max_bytes: Upper bound on the bytes read.

    Returns:
        TextPreview: The observed presence, size and decoded prefix.
    """
    return read_file_text_preview(get_testcase_path(problem_id, ordinal, ext, testcase_dir), max_bytes)


def read_checker_row_preview(
    problem_id: str, ordinal: int, testcase_dir: Path, *, is_sample: bool = False
) -> CheckerRowPreview:
    """Read what a checker case's list row shows, from both files.

    Args:
        problem_id: Owning problem id.
        ordinal: 1-based test-case ordinal.
        testcase_dir: Domain-specific test-case root.

    Returns:
        CheckerRowPreview: The input prefix and the reference's observed state.
    """
    input_preview = read_testcase_text_preview(problem_id, ordinal, "in", testcase_dir, LIST_PREVIEW_MAX_BYTES)
    reference = read_testcase_text_preview(problem_id, ordinal, "ref", testcase_dir, LIST_PREVIEW_MAX_BYTES)
    output = (
        read_testcase_text_preview(problem_id, ordinal, "out", testcase_dir, LIST_PREVIEW_MAX_BYTES)
        if is_sample
        else ABSENT_PREVIEW
    )
    return CheckerRowPreview(input_preview=input_preview.text, reference=reference, output=output)
