#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The engine's entry point: records in, one complete result out.

Sources are split by grouper, problem and language, and each group is one
Dolos run: sources of different groupers, problems or languages never meet.
Runs are sequential, and the first failure aborts the analysis, so a caller
either gets every pair or an exception.

The engine applies no reading filter. Every attempt it receives is compared,
whatever its verdict; problem selection, score thresholds and enrolment belong
to whoever reads the result.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from similarity.engine.dolos_output import DOLOS_PARAMETERS
from similarity.engine.dolos_runner import (
    check_timeout,
    input_file_name,
    probe_version,
    resolve_executable,
    run_dolos,
)
from similarity.engine.errors import InvalidInputError
from similarity.engine.languages import DOLOS_PARSER_BY_LANGUAGE_ID
from similarity.engine.reduction import PairKey, merge_best, reduce_partition, uncomparable_submissions
from similarity.engine.types import ENGINE_ADAPTER_VERSION, AnalysisResult, EngineInfo, PairScore, SourceRecord

# A partition is everything Dolos compares in one run.
_PartitionKey = tuple[str, str, str]

_IDENTIFIER_FIELDS = ("grouper_id", "participant_id", "problem_id", "language_id", "submission_id")


def _validated(records: Iterable[SourceRecord]) -> list[SourceRecord]:
    """Materialize the input and enforce its contract."""
    checked = list(records)
    seen: set[str] = set()
    for record in checked:
        for field in _IDENTIFIER_FIELDS:
            value = getattr(record, field)
            if not isinstance(value, str) or not value:
                raise InvalidInputError(f"every record needs a non-empty string {field}")
        if not isinstance(record.source_code, str):
            raise InvalidInputError("every record needs its source code as a string")
        if record.submission_id in seen:
            raise InvalidInputError("submission identifiers must be unique across the input")
        seen.add(record.submission_id)
    return checked


def _partitions(records: Iterable[SourceRecord]) -> dict[_PartitionKey, list[SourceRecord]]:
    """Group supported records by grouper, problem and language.

    Partitions and their records come back in a canonical order, so the
    arguments Dolos receives do not depend on the order of the input.
    """
    grouped: defaultdict[_PartitionKey, list[SourceRecord]] = defaultdict(list)
    for record in records:
        grouped[(record.grouper_id, record.problem_id, record.language_id)].append(record)
    return {key: sorted(grouped[key], key=lambda record: record.submission_id) for key in sorted(grouped)}


async def engine_version(dolos_executable: str = "dolos") -> str:
    """Return the validated Dolos version the executable reports.

    A caller that runs the engine for a long time uses this once at start-up to
    refuse a deployment whose Dolos is missing or not the validated version,
    instead of discovering it on the first analysis.

    Args:
        dolos_executable: Name or path of the Dolos executable.

    Returns:
        The reported version, always the validated one.

    Raises:
        DolosUnavailableError: If Dolos is missing, unusable or not the
            validated version.
    """
    return await probe_version(resolve_executable(dolos_executable))


async def analyze(
    records: Iterable[SourceRecord],
    *,
    timeout_seconds: float,
    dolos_executable: str = "dolos",
) -> AnalysisResult:
    """Compute the best similarity score of every participant pair.

    Args:
        records: The sources to compare. Submission identifiers must be unique.
        timeout_seconds: Wall-clock limit of each Dolos run, one run per
            grouper, problem and language. The caller owns the value; the
            engine has no default.
        dolos_executable: Name or path of the Dolos executable.

    Returns:
        Every pair that has a comparison, the submissions that could not be
        compared, the submissions in unsupported languages, and the engine
        identification.

    Raises:
        InvalidInputError: If a record or the timeout violates the contract.
        DolosUnavailableError: If Dolos is missing or not the validated version.
        DolosProcessError: If a Dolos run exits with a non-zero status.
        DolosTimeoutError: If a Dolos run overruns the timeout.
        DolosOutputError: If a Dolos report fails validation.
    """
    check_timeout(timeout_seconds)
    checked = _validated(records)
    # Resolved once: the probe and every run then start the same file, whatever
    # directory each of them runs in.
    dolos_executable = resolve_executable(dolos_executable)
    dolos_version = await probe_version(dolos_executable)

    supported = [record for record in checked if record.language_id in DOLOS_PARSER_BY_LANGUAGE_ID]
    unsupported = [record.submission_id for record in checked if record.language_id not in DOLOS_PARSER_BY_LANGUAGE_ID]

    best: dict[PairKey, PairScore] = {}
    uncomparable: list[str] = []
    for (_, _, language_id), partition in _partitions(supported).items():
        if len({record.participant_id for record in partition}) < 2:
            # Nobody to compare with: no pair can exist, and Dolos refuses a
            # single input file anyway.
            continue
        report = await run_dolos(
            dolos_executable,
            DOLOS_PARSER_BY_LANGUAGE_ID[language_id],
            [record.source_code for record in partition],
            timeout_seconds,
        )
        names = [input_file_name(index) for index in range(len(partition))]
        uncomparable.extend(uncomparable_submissions(names, partition, report))
        merge_best(best, reduce_partition(names, partition, report))

    return AnalysisResult(
        pairs=tuple(best[key] for key in sorted(best)),
        uncomparable_submission_ids=tuple(sorted(uncomparable)),
        unsupported_submission_ids=tuple(sorted(unsupported)),
        engine=EngineInfo(
            dolos_version=dolos_version,
            adapter_version=ENGINE_ADAPTER_VERSION,
            parameters=dict(DOLOS_PARAMETERS),
        ),
    )
