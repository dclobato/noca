#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Command-line seam for exercising the engine where Dolos is installed.

``python -m similarity.probe`` reads a JSON array of records on standard
input, runs the engine once, and writes one JSON object on standard output:
the complete result, or the name and message of the typed failure. It also
reports wall time and the peak resident memory of the process and of its
Dolos children. Nothing is read from or written to the file system, so the
contract tests can drive the engine inside the image without a bind mount.

``python -m similarity.probe --selfcheck`` instead analyzes a built-in pair of
sources for each supported language and exits non-zero unless every parser
scores its pair. The image build runs it, so a parser that fails to load
breaks the build instead of a later analysis.

This is a diagnostic entry point, not the worker.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import resource
import sys
import time
from dataclasses import asdict
from typing import Any

from similarity.engine import (
    SUPPORTED_LANGUAGE_IDS,
    AnalysisResult,
    SimilarityEngineError,
    SourceRecord,
    analyze,
)
from similarity.selfcheck_sources import SELFCHECK_SOURCES

_DEFAULT_TIMEOUT_SECONDS = 300.0
_RECORD_FIELDS = ("grouper_id", "participant_id", "problem_id", "language_id", "submission_id", "source_code")


def _records_from_json(text: str) -> list[SourceRecord]:
    """Build records from a JSON array of objects with the record fields."""
    return [SourceRecord(**{field: item[field] for field in _RECORD_FIELDS}) for item in json.loads(text)]


def _result_payload(result: AnalysisResult) -> dict[str, Any]:
    """Turn a result into JSON-ready data."""
    return {
        "pairs": [asdict(pair) for pair in result.pairs],
        "uncomparable_submission_ids": list(result.uncomparable_submission_ids),
        "unsupported_submission_ids": list(result.unsupported_submission_ids),
        "engine": {
            "dolos_version": result.engine.dolos_version,
            "adapter_version": result.engine.adapter_version,
            "parameters": dict(result.engine.parameters),
        },
    }


def _usage_payload(started: float) -> dict[str, Any]:
    """Report wall time and peak resident memory, in seconds and KiB."""
    return {
        "wall_seconds": round(time.monotonic() - started, 3),
        "peak_rss_kib_self": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "peak_rss_kib_children": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
    }


def _run_records(records: list[SourceRecord], timeout_seconds: float, executable: str) -> dict[str, Any]:
    """Analyze the records and describe the outcome as JSON-ready data."""
    started = time.monotonic()
    payload: dict[str, Any]
    try:
        result = asyncio.run(analyze(records, timeout_seconds=timeout_seconds, dolos_executable=executable))
        payload = {"ok": True, "result": _result_payload(result)}
    except SimilarityEngineError as exc:
        payload = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    payload["usage"] = _usage_payload(started)
    return payload


def _selfcheck_records() -> list[SourceRecord]:
    """Build one two-participant problem per supported language."""
    records = []
    for language_id, sources in sorted(SELFCHECK_SOURCES.items()):
        for participant, source in zip(("first", "second"), sources, strict=True):
            records.append(
                SourceRecord(
                    grouper_id="selfcheck",
                    participant_id=participant,
                    problem_id=language_id,
                    language_id=language_id,
                    submission_id=f"{language_id}-{participant}",
                    source_code=source,
                )
            )
    return records


def _selfcheck(timeout_seconds: float, executable: str) -> int:
    """Require every supported parser to score its built-in pair."""
    payload = _run_records(_selfcheck_records(), timeout_seconds, executable)
    if not payload["ok"]:
        print(f"selfcheck failed: {payload['error']}: {payload['message']}", file=sys.stderr)
        return 1
    scores = {pair["language_id"]: pair["score"] for pair in payload["result"]["pairs"]}
    failed = sorted(language_id for language_id in SUPPORTED_LANGUAGE_IDS if scores.get(language_id, 0.0) <= 0.5)
    if failed:
        print(f"selfcheck failed: no usable score for {', '.join(failed)}", file=sys.stderr)
        return 1
    version = payload["result"]["engine"]["dolos_version"]
    summary = ", ".join(f"{language_id}={scores[language_id]:g}" for language_id in sorted(scores))
    print(f"selfcheck ok: Dolos {version}: {summary}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the probe.

    Args:
        argv: Command-line arguments; ``sys.argv[1:]`` when omitted.

    Returns:
        The process exit status: zero unless the self-check failed. A typed
        engine failure in record mode is reported in the JSON, with status
        zero, because reporting it is the probe working.
    """
    parser = argparse.ArgumentParser(prog="python -m similarity.probe", description=__doc__.splitlines()[0])
    parser.add_argument("--selfcheck", action="store_true", help="analyze the built-in sources of every language")
    parser.add_argument("--timeout", type=float, default=_DEFAULT_TIMEOUT_SECONDS, help="seconds per Dolos run")
    parser.add_argument("--dolos", default="dolos", help="name or path of the Dolos executable")
    arguments = parser.parse_args(argv)
    if arguments.selfcheck:
        return _selfcheck(arguments.timeout, arguments.dolos)
    payload = _run_records(_records_from_json(sys.stdin.read()), arguments.timeout, arguments.dolos)
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
