#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reduction of file-pair scores to one score per participant pair.

Pure functions: no Dolos, no I/O. Every combination of two attempts by two
different participants is a candidate; the highest score wins, and the two
attempts that produced it are kept as witnesses.

A source that yielded no fingerprint takes part in no candidate. Dolos scores
such a source zero against everything, an identical copy included, so that
zero is the absence of a measurement rather than a result. Two participants
whose only attempts in common are of that kind get no pair at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import combinations

from similarity.engine.dolos_output import DolosReport
from similarity.engine.types import PairScore, SourceRecord

# A reduced pair is addressed by grouper, problem and the two participants in
# canonical order.
PairKey = tuple[str, str, str, str]


def pair_key(pair: PairScore) -> PairKey:
    """Return the key under which a pair is unique in a result.

    Args:
        pair: The pair to address.

    Returns:
        Grouper, problem, and both participants in canonical order.
    """
    return (pair.grouper_id, pair.problem_id, pair.participant_low, pair.participant_high)


def is_better(candidate: PairScore, current: PairScore) -> bool:
    """Decide whether a candidate replaces the current best of the same pair.

    The higher score wins. Equal scores are broken by the smaller witness
    tuple ``(submission_low, submission_high)``, which depends on the input
    alone and not on the order anything was processed in.

    Args:
        candidate: A new candidate for a participant pair.
        current: The best candidate seen so far for the same pair.

    Returns:
        True when the candidate must replace the current best.
    """
    if candidate.score != current.score:
        return candidate.score > current.score
    return (candidate.submission_low, candidate.submission_high) < (current.submission_low, current.submission_high)


def merge_best(best: dict[PairKey, PairScore], candidates: Mapping[PairKey, PairScore]) -> None:
    """Fold candidates into the running best per participant pair.

    Args:
        best: The running result, updated in place.
        candidates: Candidates from one more partition.
    """
    for key, candidate in candidates.items():
        current = best.get(key)
        if current is None or is_better(candidate, current):
            best[key] = candidate


def uncomparable_submissions(
    file_names: Sequence[str], records: Sequence[SourceRecord], report: DolosReport
) -> list[str]:
    """List the submissions of a run that produced no fingerprint.

    Args:
        file_names: The internal name of each record's file, by position.
        records: The records analyzed in the run.
        report: The validated Dolos report of the run.

    Returns:
        Submission identifiers, in input order.
    """
    return [
        record.submission_id for name, record in zip(file_names, records, strict=True) if report.kgram_counts[name] == 0
    ]


def reduce_partition(
    file_names: Sequence[str], records: Sequence[SourceRecord], report: DolosReport
) -> dict[PairKey, PairScore]:
    """Reduce one run to the best candidate per participant pair.

    All records share one grouper, problem and language.

    Args:
        file_names: The internal name of each record's file, by position.
        records: The records analyzed in the run.
        report: The validated Dolos report of the run.

    Returns:
        The best candidate of every participant pair that has one.
    """
    comparable = [
        (name, record) for name, record in zip(file_names, records, strict=True) if report.kgram_counts[name] > 0
    ]
    best: dict[PairKey, PairScore] = {}
    for (first_name, first), (second_name, second) in combinations(comparable, 2):
        if first.participant_id == second.participant_id:
            continue
        low, high = (first, second) if first.participant_id < second.participant_id else (second, first)
        candidate = PairScore(
            grouper_id=low.grouper_id,
            problem_id=low.problem_id,
            participant_low=low.participant_id,
            participant_high=high.participant_id,
            score=report.score(first_name, second_name),
            submission_low=low.submission_id,
            submission_high=high.submission_id,
            language_id=low.language_id,
        )
        key = pair_key(candidate)
        current = best.get(key)
        if current is None or is_better(candidate, current):
            best[key] = candidate
    return best
