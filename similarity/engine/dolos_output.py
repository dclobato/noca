#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation of a Dolos CSV report.

Nothing here trusts Dolos. A report is accepted only when its configuration
is the one the engine asked for, every input file is accounted for exactly
once, and every score is a finite number in ``[0, 1]``. Only then may a file
pair missing from ``pairs.csv`` be read as zero: Dolos 2.9.3 lists every pair,
but its documentation describes a report holding only the pairs that share a
fingerprint, and both shapes must mean the same thing.

Only ``metadata.csv``, ``files.csv`` and ``pairs.csv`` are read. ``files.csv``
also carries each source and its syntax tree, so it is streamed and all but
four columns are dropped as they pass.
"""

from __future__ import annotations

import csv
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from similarity.engine.errors import DolosOutputError

# The effective configuration every run must report in ``metadata.csv``, by
# Dolos property name and in Dolos's own spelling. No fingerprint is ever
# suppressed for being common (``maxFingerprint*``) or for matching a template,
# so the score of two sources cannot depend on what else was analyzed.
DOLOS_PARAMETERS = MappingProxyType(
    {
        "kgramLength": "23",
        "kgramsInWindow": "17",
        "maxFingerprintCount": "null",
        "maxFingerprintPercentage": "null",
        "minFragmentLength": "0",
        "minSimilarity": "0",
        "limitResults": "null",
        "includeComments": "false",
    }
)

_METADATA_HEADER = ["property", "value", "type"]
_FILES_HEADER = ["id", "ignored", "path", "content", "amountOfKgrams", "ast", "mapping", "extra"]
_PAIRS_HEADER = [
    "id",
    "leftFileId",
    "leftFilePath",
    "rightFileId",
    "rightFilePath",
    "similarity",
    "totalOverlap",
    "longestFragment",
    "leftCovered",
    "rightCovered",
]

# ``files.csv`` holds whole sources and syntax trees in single fields, far past
# the csv module's 128 KiB default.
csv.field_size_limit(sys.maxsize)


@dataclass(frozen=True, slots=True)
class DolosReport:
    """The validated content of one Dolos report.

    Attributes:
        kgram_counts: Fingerprint count of every input file, by file name.
        scores: Similarity of each file pair Dolos listed, keyed by the two
            file names in sorted order. A pair of input files absent from this
            mapping scored zero.
    """

    kgram_counts: dict[str, int]
    scores: dict[tuple[str, str], float]

    def score(self, first: str, second: str) -> float:
        """Return the similarity of two input files, zero when not listed.

        Args:
            first: One input file name.
            second: The other input file name.

        Returns:
            The similarity Dolos reported, or ``0.0`` for an unlisted pair.
        """
        key = (first, second) if first < second else (second, first)
        return self.scores.get(key, 0.0)


def _open_rows(path: Path, header: list[str]) -> list[dict[str, str]]:
    """Read a small CSV file whole, enforcing its exact header."""
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, strict=True)
            if reader.fieldnames != header:
                raise DolosOutputError(f"{path.name} has an unexpected header")
            return [_checked_row(path, row) for row in reader]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DolosOutputError(f"{path.name} is missing or unreadable") from exc


def _checked_row(path: Path, row: dict[str, str]) -> dict[str, str]:
    """Reject a row with too few or too many fields."""
    if None in row or any(value is None for value in row.values()):
        raise DolosOutputError(f"{path.name} has a row with the wrong number of fields")
    return row


def _non_negative_int(path: Path, text: str) -> int:
    """Parse a non-negative decimal integer field."""
    if not text.isascii() or not text.isdigit():
        raise DolosOutputError(f"{path.name} has a non-integer field")
    return int(text)


def _check_metadata(path: Path, parser: str) -> None:
    """Verify the run used exactly the configuration the engine fixed."""
    rows = _open_rows(path, _METADATA_HEADER)
    properties = {row["property"]: row["value"] for row in rows}
    if len(properties) != len(rows):
        raise DolosOutputError("metadata.csv repeats a property")
    expected = {**DOLOS_PARAMETERS, "language": parser, "languageDetected": "false", "warnings": ""}
    for name, value in expected.items():
        if properties.get(name) != value:
            raise DolosOutputError(f"Dolos ran with an unexpected {name}")


def _read_files(path: Path, expected_files: Sequence[str]) -> tuple[dict[str, int], dict[str, str]]:
    """Stream ``files.csv`` and prove every input file was processed once.

    Returns:
        Fingerprint count by file name, and file name by Dolos file id.
    """
    expected = set(expected_files)
    kgram_counts: dict[str, int] = {}
    name_by_id: dict[str, str] = {}
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, strict=True)
            if reader.fieldnames != _FILES_HEADER:
                raise DolosOutputError("files.csv has an unexpected header")
            for row in reader:
                _checked_row(path, row)
                name, file_id = row["path"], row["id"]
                if name not in expected:
                    raise DolosOutputError("files.csv lists a file that was not submitted")
                if name in kgram_counts or file_id in name_by_id:
                    raise DolosOutputError("files.csv lists a file or an id twice")
                if row["ignored"] != "false":
                    raise DolosOutputError("Dolos ignored an input file")
                _non_negative_int(path, file_id)
                kgram_counts[name] = _non_negative_int(path, row["amountOfKgrams"])
                name_by_id[file_id] = name
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DolosOutputError("files.csv is missing or unreadable") from exc
    if len(kgram_counts) != len(expected):
        raise DolosOutputError("files.csv does not cover every input file")
    return kgram_counts, name_by_id


def _read_pairs(path: Path, name_by_id: dict[str, str]) -> dict[tuple[str, str], float]:
    """Read ``pairs.csv`` against the validated file table."""
    scores: dict[tuple[str, str], float] = {}
    for row in _open_rows(path, _PAIRS_HEADER):
        left = name_by_id.get(row["leftFileId"])
        right = name_by_id.get(row["rightFileId"])
        if left is None or right is None:
            raise DolosOutputError("pairs.csv references an unknown file id")
        if left != row["leftFilePath"] or right != row["rightFilePath"]:
            raise DolosOutputError("pairs.csv disagrees with files.csv about a file")
        if left == right:
            raise DolosOutputError("pairs.csv compares a file with itself")
        key = (left, right) if left < right else (right, left)
        if key in scores:
            raise DolosOutputError("pairs.csv lists a pair twice")
        try:
            score = float(row["similarity"])
        except ValueError as exc:
            raise DolosOutputError("pairs.csv has a non-numeric similarity") from exc
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise DolosOutputError("pairs.csv has a similarity outside [0, 1]")
        scores[key] = score
    return scores


def read_report(report_dir: Path, expected_files: Sequence[str], parser: str) -> DolosReport:
    """Validate a Dolos CSV report and extract what the engine needs.

    Args:
        report_dir: The directory Dolos wrote its CSV files into.
        expected_files: The input file names, exactly as passed to Dolos.
        parser: The Dolos parser the run was asked to use.

    Returns:
        The fingerprint count of every input file and the listed scores.

    Raises:
        DolosOutputError: If any file is missing or malformed, the
            configuration differs from the fixed one, an input file is
            unaccounted for, or a score is not a finite number in ``[0, 1]``.
    """
    _check_metadata(report_dir / "metadata.csv", parser)
    kgram_counts, name_by_id = _read_files(report_dir / "files.csv", expected_files)
    scores = _read_pairs(report_dir / "pairs.csv", name_by_id)
    return DolosReport(kgram_counts=kgram_counts, scores=scores)
