#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Validation of an engine result against the submissions it was computed from.

Everything here is pure: a result is checked against the attempt that loaded
its input. Publication then proves, under lock, that the database still holds
exactly those submissions, which makes these checks hold for the stored rows.

A result that fails is a breach of the engine contract, not a stale analysis:
nothing is stored and the set stays due.
"""

from __future__ import annotations

import math
import unicodedata

from similarity.arena_source.loading import Attempt
from similarity.engine import SUPPORTED_LANGUAGE_IDS, AnalysisResult, PairScore, SimilarityEngineError
from similarity.sources import InvalidAnalysisResultError

__all__ = [
    "MAX_FAILURE_MESSAGE_LENGTH",
    "InvalidAnalysisResultError",
    "failure_diagnostic",
    "unsupported_submission_count",
    "validate_result",
]

MAX_FAILURE_MESSAGE_LENGTH = 500
_MAX_FAILURE_CODE_LENGTH = 64


def _check_pair(attempt: Attempt, pair: PairScore) -> None:
    if pair.grouper_id != attempt.closure.problem_set_id:
        raise InvalidAnalysisResultError("A pair belongs to another grouper.")
    if pair.problem_id not in attempt.closure.available_problem_ids:
        raise InvalidAnalysisResultError("A pair names a problem outside the frozen composition.")
    if not pair.participant_low < pair.participant_high:
        raise InvalidAnalysisResultError("A pair is not in canonical participant order.")
    if not (math.isfinite(pair.score) and 0.0 <= pair.score <= 1.0):
        raise InvalidAnalysisResultError("A pair has a score outside [0, 1].")
    if pair.language_id not in SUPPORTED_LANGUAGE_IDS:
        raise InvalidAnalysisResultError("A pair names an unsupported language.")
    for participant, submission in (
        (pair.participant_low, pair.submission_low),
        (pair.participant_high, pair.submission_high),
    ):
        origin = attempt.origins.get(submission)
        if origin is None:
            raise InvalidAnalysisResultError("A witness is not one of the loaded submissions.")
        if origin.user_id != participant or origin.problem_id != pair.problem_id:
            raise InvalidAnalysisResultError("A witness does not belong to its participant and problem.")
        if origin.language_id != pair.language_id:
            raise InvalidAnalysisResultError("A witness is not written in the pair's language.")


def _check_id_list(attempt: Attempt, submission_ids: tuple[str, ...], label: str) -> set[str]:
    unique = set(submission_ids)
    if len(unique) != len(submission_ids):
        raise InvalidAnalysisResultError(f"The {label} submissions are listed more than once.")
    if not unique <= attempt.origins.keys():
        raise InvalidAnalysisResultError(f"The {label} submissions include one that was not loaded.")
    return unique


def validate_result(attempt: Attempt, result: AnalysisResult) -> None:
    """Check that a result is a consistent description of an attempt's input.

    Args:
        attempt: The load the result was computed from.
        result: The engine's result.

    Raises:
        InvalidAnalysisResultError: When a pair is foreign, misordered,
            duplicated, out of range or inconsistent with its witnesses, or a
            set-aside submission list is duplicated or foreign.
    """
    seen: set[tuple[str, str, str]] = set()
    for pair in result.pairs:
        _check_pair(attempt, pair)
        key = (pair.problem_id, pair.participant_low, pair.participant_high)
        if key in seen:
            raise InvalidAnalysisResultError("A participant pair is listed twice for one problem.")
        seen.add(key)
    unsupported = _check_id_list(attempt, result.unsupported_submission_ids, "unsupported")
    uncomparable = _check_id_list(attempt, result.uncomparable_submission_ids, "uncomparable")
    if unsupported & uncomparable:
        raise InvalidAnalysisResultError("A submission is both unsupported and uncomparable.")
    for submission_id in unsupported:
        if attempt.origins[submission_id].language_id in SUPPORTED_LANGUAGE_IDS:
            raise InvalidAnalysisResultError("A submission in a supported language is listed as unsupported.")


def unsupported_submission_count(attempt: Attempt) -> int:
    """Count the loaded submissions written in a language the engine has no parser for.

    A failed analysis returns no result to take this count from, yet the
    submissions it would have set aside are known from the load alone.

    Args:
        attempt: The load to count.

    Returns:
        How many loaded submissions are in an unsupported language.
    """
    return sum(1 for origin in attempt.origins.values() if origin.language_id not in SUPPORTED_LANGUAGE_IDS)


def failure_diagnostic(error: SimilarityEngineError) -> tuple[str, str]:
    """Reduce an engine failure to what is stored on a failed run.

    The engine guarantees its messages carry no source text or identifier.
    This still bounds the length and removes control characters, so a stored
    diagnostic is always a short single line.

    Args:
        error: The typed engine failure.

    Returns:
        The error class name and the sanitised message.
    """
    printable = "".join(" " if unicodedata.category(char).startswith("C") else char for char in str(error))
    message = " ".join(printable.split())[:MAX_FAILURE_MESSAGE_LENGTH]
    return type(error).__name__[:_MAX_FAILURE_CODE_LENGTH], message
