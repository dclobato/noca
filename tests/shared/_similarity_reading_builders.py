#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Small builders for the similarity reading tests."""

from __future__ import annotations

from shared.services.similarity_reading import PairScoreInput, Participant, Problem


def people(*identifiers: str) -> list[Participant]:
    """Build participants whose display key is their identifier.

    Args:
        *identifiers: Participant identifiers.

    Returns:
        One participant per identifier.
    """
    return [Participant(identifier, sort_key=identifier) for identifier in identifiers]


def problem_list(*identifiers: str) -> list[Problem]:
    """Build available problems whose display key is their identifier.

    Args:
        *identifiers: Problem identifiers.

    Returns:
        One problem per identifier.
    """
    return [Problem(identifier, sort_key=identifier) for identifier in identifiers]


def score(problem_id: str, first: str, second: str, value: float) -> PairScoreInput:
    """Build a score whose witnesses name their problem and participant.

    Args:
        problem_id: The problem compared.
        first: One participant.
        second: The other participant.
        value: The raw score.

    Returns:
        The score, with witnesses ``<problem>:<participant>``.
    """
    return PairScoreInput(problem_id, first, second, value, f"{problem_id}:{first}", f"{problem_id}:{second}")
