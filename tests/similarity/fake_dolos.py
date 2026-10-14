#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A stand-in for the Dolos CLI that needs no Node and can misbehave on demand.

The engine tests on the host run against this instead of the real binary: it
writes reports in the exact Dolos 2.9.3 CSV layout, and a scenario file makes
it crash, hang, leave a child behind, or lie about its version or configuration. What the real
binary computes is checked separately, inside the image.

Scoring is deliberately trivial so a test can read a score off its sources: a
source's fingerprints are its distinct whitespace-separated words, a source
with fewer than ``MIN_WORDS`` of them has none, and two sources score the
Jaccard index of their word sets.
"""

from __future__ import annotations

import csv
import json
import os
import stat
import subprocess
import sys
import time
from itertools import combinations
from pathlib import Path
from typing import Any

MIN_WORDS = 3

METADATA_DEFAULTS = {
    "reportName": "report",
    "kgramLength": "23",
    "kgramsInWindow": "17",
    "language": "python",
    "maxFingerprintCount": "null",
    "maxFingerprintPercentage": "null",
    "minFragmentLength": "0",
    "limitResults": "null",
    "minSimilarity": "0",
    "sortBy": "total overlap",
    "fragmentSortBy": "file order",
    "kgramData": "false",
    "includeComments": "false",
    "createdAt": "2026-10-13T06:17:43.499Z",
    "languageDetected": "false",
    "warnings": "",
}

FILES_HEADER = ["id", "ignored", "path", "content", "amountOfKgrams", "ast", "mapping", "extra"]
PAIRS_HEADER = [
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


def words(source: str) -> set[str]:
    """Return the fake fingerprints of a source."""
    found = set(source.split())
    return found if len(found) >= MIN_WORDS else set()


def fake_score(first: str, second: str) -> float:
    """Return the score the fake assigns to two sources."""
    left, right = words(first), words(second)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def write_report(
    report_dir: Path,
    files: list[tuple[str, int]],
    pairs: list[tuple[str, str, str]],
    *,
    metadata: dict[str, str] | None = None,
) -> None:
    """Write a report in the Dolos 2.9.3 CSV layout.

    Args:
        report_dir: Where to write; created when missing.
        files: ``(path, fingerprint count)`` per input file, in id order.
        pairs: ``(left path, right path, similarity text)`` rows.
        metadata: Properties overriding ``METADATA_DEFAULTS``.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    with (report_dir / "metadata.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["property", "value", "type"])
        for name, value in {**METADATA_DEFAULTS, **(metadata or {})}.items():
            writer.writerow([name, value, "string"])
    ids = {path: str(index) for index, (path, _) in enumerate(files)}
    with (report_dir / "files.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(FILES_HEADER)
        for path, kgrams in files:
            writer.writerow([ids[path], "false", path, "line one\nline two", kgrams, '["(","module",")"]', "[]", ""])
    with (report_dir / "pairs.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(PAIRS_HEADER)
        for index, (left, right, similarity) in enumerate(pairs):
            writer.writerow([100 + index, ids[left], left, ids[right], right, similarity, 0, 0, 0, 0])


def _option(argv: list[str], name: str) -> str:
    """Return the value following a command-line option."""
    return argv[argv.index(name) + 1]


def _log_call(scenario_path: Path, argv: list[str], inputs: list[str]) -> None:
    """Append what the fake was asked to do, for the tests to inspect."""
    cwd = Path.cwd()
    call = {
        "argv": argv,
        "cwd": str(cwd),
        "cwd_mode": stat.S_IMODE(cwd.stat().st_mode),
        "listing": sorted(entry.name for entry in cwd.iterdir()),
        "sources": {name: Path(name).read_text(encoding="utf-8") for name in inputs},
        "pid": os.getpid(),
    }
    with scenario_path.with_name("calls.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(call) + "\n")


def _leave_orphan(scenario_path: Path, *, holds_output: bool) -> None:
    """Start a long-lived child that outlives the fake, and record its pid.

    Args:
        scenario_path: The scenario file; the pid goes in ``orphan.pid`` beside it.
        holds_output: Whether the child keeps the fake's standard output open,
            which is what makes the engine see a run that never finishes.
    """
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)"],
        stdin=subprocess.DEVNULL,
        stdout=None if holds_output else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    scenario_path.with_name("orphan.pid").write_text(str(child.pid), encoding="utf-8")


def main(scenario_path: Path, argv: list[str]) -> int:
    """Behave like ``dolos`` for one invocation.

    Args:
        scenario_path: JSON file describing how to behave.
        argv: The arguments the engine passed.

    Returns:
        The exit status to report.
    """
    scenario: dict[str, Any] = json.loads(scenario_path.read_text(encoding="utf-8"))
    if argv[:1] == ["--version"]:
        print(scenario.get("version_output", "Dolos v2.9.3\nNode v24.19.0\nTree-sitter ^0.25.0"))
        return int(scenario.get("version_exit", 0))

    inputs = [argument for argument in argv if argument.endswith(".src")]
    _log_call(scenario_path, argv, inputs)
    if scenario.get("echo_sources"):
        for name in inputs:
            sys.stdout.write(Path(name).read_text(encoding="utf-8"))
            sys.stderr.write(Path(name).read_text(encoding="utf-8"))
    if scenario.get("orphan"):
        _leave_orphan(scenario_path, holds_output=scenario["orphan"] == "holding")
    if scenario.get("hang"):
        time.sleep(600)
    if scenario.get("exit"):
        return int(scenario["exit"])

    sources = {name: Path(name).read_text(encoding="utf-8") for name in inputs}
    files = [(name, len(words(source))) for name, source in sources.items()]
    pairs = []
    for left, right in combinations(inputs, 2):
        score = fake_score(sources[left], sources[right])
        if score == 0.0 and scenario.get("sparse"):
            continue
        pairs.append((left, right, repr(score) if score else "0"))
    if scenario.get("drop_last_file"):
        files = files[:-1]
        pairs = [pair for pair in pairs if inputs[-1] not in pair[:2]]
    metadata = {"language": _option(argv, "--language"), **scenario.get("metadata", {})}
    write_report(Path(_option(argv, "--output-destination")), files, pairs, metadata=metadata)
    return 0
