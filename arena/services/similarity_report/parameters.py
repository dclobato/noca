#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The URL form of the three reading parameters.

``problems``, ``threshold`` and ``n`` are the whole of a shared view. This module
only maps their query-string spelling to the shared ``RequestedParameters`` and
back; every rule (limits, automatic N, capping) lives in
``shared.services.similarity_reading.parameters`` and is not repeated here.

The parameters are filters for reading stored scores. They are never persisted
and never grant access.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from shared.services.similarity_reading import (
    DEFAULT_THRESHOLD,
    INVALID_MINIMUM_PROBLEMS,
    INVALID_THRESHOLD,
    EffectiveParameters,
    MinimumProblemsMode,
    ReadingParameterError,
    RequestedParameters,
)

AUTO = "auto"


def parse_reading_parameters(
    *, problems: Sequence[str], threshold: str | None, minimum_problems: str | None
) -> RequestedParameters:
    """Turn query-string values into the shared requested parameters.

    Args:
        problems: Every value of the ``problems`` key, ``[]`` when the key is
            absent. A present key with no identifier (``problems=``) is an
            explicitly empty selection. Values may be repeated or comma-joined.
        threshold: The ``threshold`` value, ``None`` when omitted.
        minimum_problems: The ``n`` value, ``auto`` or an integer, ``None`` when
            omitted.

    Returns:
        The requested parameters; normalization and validation of the values
        happen in the shared reading.

    Raises:
        ReadingParameterError: If the threshold is not a number, or ``n`` is
            neither ``auto`` nor an integer.
    """
    selection: tuple[str, ...] | None = None
    if problems:
        selection = tuple(
            dict.fromkeys(part.strip() for value in problems for part in value.split(",") if part.strip())
        )
    return RequestedParameters(
        problems=selection,
        threshold=_parse_threshold(threshold),
        minimum_problems=_parse_minimum_problems(minimum_problems),
    )


def _parse_threshold(raw: str | None) -> float:
    if raw is None or raw.strip() == "":
        return DEFAULT_THRESHOLD
    try:
        value = float(raw)
    except ValueError as exc:
        raise ReadingParameterError(INVALID_THRESHOLD, "the threshold must be a number") from exc
    if not math.isfinite(value):
        raise ReadingParameterError(INVALID_THRESHOLD, "the threshold must be a finite number")
    return value


def _parse_minimum_problems(raw: str | None) -> int | None:
    if raw is None or raw.strip() == "" or raw.strip().lower() == AUTO:
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ReadingParameterError(INVALID_MINIMUM_PROBLEMS, "n must be 'auto' or an integer") from exc


def reading_query_params(effective: EffectiveParameters) -> Mapping[str, str]:
    """Serialize effective parameters into the URL spelling.

    Args:
        effective: The normalized parameters of a reading.

    Returns:
        ``problems`` (always present, so an empty selection stays ``problems=``),
        ``threshold`` and ``n`` as strings. ``n`` is ``auto`` in
        automatic mode and the requested (uncapped) integer in manual mode.
    """
    manual = effective.minimum_problems_mode is MinimumProblemsMode.MANUAL
    return {
        "problems": ",".join(effective.selected_problems),
        "threshold": repr(effective.threshold),
        "n": str(effective.minimum_problems_requested) if manual else AUTO,
    }
