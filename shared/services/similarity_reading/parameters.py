#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Normalization of the three reading parameters.

The contract is independent of HTTP: a caller turns its own representation
(``problems``, ``threshold`` and ``n=auto|<integer>`` in a URL, for example)
into ``RequestedParameters`` and serializes ``EffectiveParameters`` back.

Rules, with ``m`` the number of selected problems:

- An omitted selection is every available problem; an empty one is none; one
  problem is valid. Repeated identifiers collapse. An unknown or unavailable
  problem is rejected.
- The threshold is a finite number in ``[0, 1]``, 0.9 by default.
- Automatic N is ``max(2, ceil(m / 2))``. Manual N is an integer of at least 2,
  capped at ``m``; it stays manual after the cap, so the mode is kept apart
  from the value.
- With ``m < 2`` N does not apply: the effective N is ``None`` and no group is
  formed. That is a valid reading, never an error and never N of 0 or 1. A
  manual N is still validated.

``bool`` is rejected for the threshold and for N although Python treats it as
an integer, and a float N is rejected even when it is integral.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from .projection import order_problems
from .types import EffectiveParameters, MinimumProblemsMode, Problem, RequestedParameters

MINIMUM_PROBLEMS_FLOOR = 2

UNKNOWN_PROBLEM = "unknown_problem"
INVALID_THRESHOLD = "invalid_threshold"
INVALID_MINIMUM_PROBLEMS = "invalid_minimum_problems"


class ReadingParameterError(ValueError):
    """A reading parameter the user supplied is not acceptable.

    Attributes:
        code: Stable machine-readable reason: ``unknown_problem``,
            ``invalid_threshold`` or ``invalid_minimum_problems``.
    """

    def __init__(self, code: str, message: str) -> None:
        """Store the reason code next to the message.

        Args:
            code: Stable machine-readable reason.
            message: Human-readable description.
        """
        super().__init__(message)
        self.code = code


def automatic_minimum_problems(selected_count: int) -> int | None:
    """Return the automatic N for a number of selected problems.

    Args:
        selected_count: How many problems are selected.

    Returns:
        ``max(2, ceil(selected_count / 2))``, or ``None`` when fewer than two
        problems are selected.
    """
    if selected_count < MINIMUM_PROBLEMS_FLOOR:
        return None
    return max(MINIMUM_PROBLEMS_FLOOR, math.ceil(selected_count / 2))


def _normalize_selection(problems: tuple[Problem, ...], requested: Iterable[str] | None) -> tuple[str, ...]:
    """Return the selection in problem order, without duplicates."""
    available = [problem.problem_id for problem in problems if problem.available]
    if requested is None:
        return tuple(available)
    if isinstance(requested, str):
        raise TypeError("the problem selection must be a sequence of identifiers, not a string")
    wanted = set(requested)
    if not wanted <= set(available):
        raise ReadingParameterError(UNKNOWN_PROBLEM, "the selection names a problem that is not available")
    return tuple(problem_id for problem_id in available if problem_id in wanted)


def _normalize_threshold(threshold: object) -> float:
    """Return the threshold as a float, or reject it."""
    if isinstance(threshold, bool) or not isinstance(threshold, int | float):
        raise ReadingParameterError(INVALID_THRESHOLD, "the threshold must be a number")
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ReadingParameterError(INVALID_THRESHOLD, "the threshold must be a finite number between 0 and 1")
    return float(threshold)


def _validate_minimum_problems(minimum_problems: object) -> int:
    """Return a manual N, or reject it."""
    if isinstance(minimum_problems, bool) or not isinstance(minimum_problems, int):
        raise ReadingParameterError(INVALID_MINIMUM_PROBLEMS, "the minimum number of problems must be an integer")
    if minimum_problems < MINIMUM_PROBLEMS_FLOOR:
        raise ReadingParameterError(INVALID_MINIMUM_PROBLEMS, "the minimum number of problems must be at least 2")
    return minimum_problems


def normalize_parameters(
    problems: Iterable[Problem],
    requested: RequestedParameters | None = None,
) -> EffectiveParameters:
    """Validate the requested parameters and return the effective ones.

    Args:
        problems: The problems of the grouper, in any order.
        requested: What the caller asked for; ``None`` is every default.

    Returns:
        The normalized parameters.

    Raises:
        ReadingParameterError: If the selection names an unknown or unavailable
            problem, the threshold is not a finite number in ``[0, 1]``, or a
            manual N is not an integer of at least 2.
        ValueError: If a problem identifier appears twice in ``problems``.
    """
    request = requested if requested is not None else RequestedParameters()
    selected = _normalize_selection(order_problems(problems), request.problems)
    threshold = _normalize_threshold(request.threshold)
    automatic = automatic_minimum_problems(len(selected))

    if request.minimum_problems is None:
        mode = MinimumProblemsMode.AUTO
        requested_minimum = None
        effective = automatic
    else:
        mode = MinimumProblemsMode.MANUAL
        requested_minimum = _validate_minimum_problems(request.minimum_problems)
        effective = None if automatic is None else min(requested_minimum, len(selected))

    return EffectiveParameters(
        selected_problems=selected,
        threshold=threshold,
        minimum_problems_mode=mode,
        minimum_problems_requested=requested_minimum,
        minimum_problems=effective,
        groups_applicable=effective is not None,
    )
