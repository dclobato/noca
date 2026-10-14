#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Order of the inputs and projection of the scores onto a universe.

Order never depends on the position of an item in an input sequence.
Participants sort by ``(sort_key, participant_id)`` and problems by
``(sort_key, problem_id)``, so permuting any input returns the same reading.

The caller owns the universe: the participants it passes are the ones that
exist for this reading. Scores and sizes of anyone else are dropped here, which
is how removing or reinstating a participant changes a reading without a new
analysis. Everything else that doesn't fit is a caller error and raises
``ValueError``; a score is never repaired or invented.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping

from .types import AttemptSize, PairScoreInput, Participant, Problem

type PairKey = tuple[str, str]
type ProjectedScores = Mapping[str, Mapping[PairKey, PairScoreInput]]


def canonical_pair(first: str, second: str) -> PairKey:
    """Return two participant identifiers in the engine's canonical order.

    Args:
        first: One participant.
        second: The other participant.

    Returns:
        The two identifiers, lowest first by plain string comparison.
    """
    return (first, second) if first < second else (second, first)


def order_participants(participants: Iterable[Participant]) -> tuple[Participant, ...]:
    """Sort the universe by ``(sort_key, participant_id)``.

    Args:
        participants: The universe, in any order.

    Returns:
        The participants in key order.

    Raises:
        ValueError: If an identifier appears twice.
    """
    ordered = tuple(sorted(participants, key=lambda item: (item.sort_key, item.participant_id)))
    identifiers = [item.participant_id for item in ordered]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("a participant appears more than once in the universe")
    return ordered


def order_problems(problems: Iterable[Problem]) -> tuple[Problem, ...]:
    """Sort the problems by ``(sort_key, problem_id)``.

    Args:
        problems: The problems of the grouper, in any order.

    Returns:
        The problems in key order.

    Raises:
        ValueError: If an identifier appears twice.
    """
    ordered = tuple(sorted(problems, key=lambda item: (item.sort_key, item.problem_id)))
    identifiers = [item.problem_id for item in ordered]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("a problem appears more than once")
    return ordered


def _require_available(problem_id: str, availability: Mapping[str, bool], what: str) -> None:
    """Reject data that names an unknown or unavailable problem."""
    if problem_id not in availability:
        raise ValueError(f"{what} names a problem that was not received")
    if not availability[problem_id]:
        raise ValueError(f"{what} names an unavailable problem")


def _canonical_score(score: PairScoreInput) -> PairScoreInput:
    """Put a score's pair in canonical order, moving the witnesses with it."""
    if score.participant_low < score.participant_high:
        return score
    return PairScoreInput(
        problem_id=score.problem_id,
        participant_low=score.participant_high,
        participant_high=score.participant_low,
        score=score.score,
        submission_low=score.submission_high,
        submission_high=score.submission_low,
    )


def project_scores(
    participants: Iterable[Participant],
    problems: Iterable[Problem],
    scores: Iterable[PairScoreInput],
) -> dict[str, dict[PairKey, PairScoreInput]]:
    """Validate the scores and keep those between two members of the universe.

    Every score is validated, including the ones dropped afterwards, so whether
    the input is coherent never depends on who is in the universe.

    Args:
        participants: The universe.
        problems: The problems of the grouper.
        scores: The stored scores, in any order and either pair order.

    Returns:
        For each available problem, the kept scores by canonical pair.

    Raises:
        ValueError: If a score names an unknown or unavailable problem, pairs a
            participant with itself, is not a finite number in ``[0, 1]``, or
            repeats a problem and pair.
    """
    universe = {item.participant_id for item in participants}
    availability = {item.problem_id: item.available for item in problems}
    projected: dict[str, dict[PairKey, PairScoreInput]] = {
        problem_id: {} for problem_id, available in availability.items() if available
    }
    seen: set[tuple[str, PairKey]] = set()
    for raw in scores:
        _require_available(raw.problem_id, availability, "a score")
        if raw.participant_low == raw.participant_high:
            raise ValueError("a score pairs a participant with itself")
        value = raw.score
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ValueError("a score is not a finite number")
        if not 0 <= value <= 1:
            raise ValueError("a score is outside [0, 1]")
        score = _canonical_score(raw)
        pair = (score.participant_low, score.participant_high)
        if (score.problem_id, pair) in seen:
            raise ValueError("a problem and pair appear more than once")
        seen.add((score.problem_id, pair))
        if pair[0] in universe and pair[1] in universe:
            projected[score.problem_id][pair] = score
    return projected


def project_sizes(
    participants: Iterable[Participant],
    problems: Iterable[Problem],
    attempt_sizes: Iterable[AttemptSize],
) -> dict[str, list[int]]:
    """Validate the attempt sizes and keep those of the universe.

    Args:
        participants: The universe.
        problems: The problems of the grouper.
        attempt_sizes: One entry per eligible attempt, in any order.

    Returns:
        For each available problem, the sizes of the universe's attempts.

    Raises:
        ValueError: If a size names an unknown or unavailable problem or is not
            a non-negative integer.
    """
    universe = {item.participant_id for item in participants}
    availability = {item.problem_id: item.available for item in problems}
    sizes: dict[str, list[int]] = {problem_id: [] for problem_id, available in availability.items() if available}
    for attempt in attempt_sizes:
        _require_available(attempt.problem_id, availability, "an attempt size")
        size = attempt.size_bytes
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError("an attempt size is not a non-negative integer")
        if attempt.participant_id in universe:
            sizes[attempt.problem_id].append(size)
    return sizes
