#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Resolve the validation strategy named by a creation-chooser route parameter.

A problem's strategy is chosen once, on the way into the creation editor, and is
immutable afterwards. Both the Web and Arena chooser flows name it in the URL
(``/new/{validator_type}``) rather than in an editable form field, so no crafted
POST can select or change one.

Every stored strategy -- ``standard``, ``interactive`` and ``checker`` -- can be
created from the chooser, so there are two outcomes: a strategy opens its editor,
and anything else is **unknown** and answers ``404``.

The route parameter is deliberately typed ``str`` at the handler and resolved
here. Typed as the enum, FastAPI answers ``422`` before the handler runs, and
``shared.error_handlers`` renders that as a neutral JSON ``{"error": ...}`` body
-- wrong for an HTML admin page.
"""

from __future__ import annotations

from shared.enumerations import ProblemValidatorType

#: Strategies a creation chooser may open an editor for, in display order.
CHOOSABLE_VALIDATOR_TYPES: tuple[ProblemValidatorType, ...] = (
    ProblemValidatorType.STANDARD,
    ProblemValidatorType.INTERACTIVE,
    ProblemValidatorType.OUTPUT_CHECKER,
)


class UnknownValidatorChoiceError(ValueError):
    """Raised when a chooser route parameter names no known strategy."""


def resolve_validator_choice(raw: str) -> ProblemValidatorType:
    """Return the strategy a creation-chooser route parameter names.

    Args:
        raw: The raw ``{validator_type}`` path segment.

    Returns:
        ProblemValidatorType: The choosable strategy the segment names.

    Raises:
        UnknownValidatorChoiceError: If the segment names no strategy.
    """
    try:
        return ProblemValidatorType(raw)
    except ValueError as exc:
        raise UnknownValidatorChoiceError(f"Unknown validation strategy: {raw!r}.") from exc
