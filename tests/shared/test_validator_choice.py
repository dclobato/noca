#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The creation chooser's route-parameter resolver (#16: every strategy is creatable)."""

from __future__ import annotations

import pytest

from shared.enumerations import ProblemValidatorType
from shared.services.validator_choice import (
    CHOOSABLE_VALIDATOR_TYPES,
    UnknownValidatorChoiceError,
    resolve_validator_choice,
)


def test_every_stored_strategy_is_choosable_in_display_order() -> None:
    assert CHOOSABLE_VALIDATOR_TYPES == (
        ProblemValidatorType.STANDARD,
        ProblemValidatorType.INTERACTIVE,
        ProblemValidatorType.OUTPUT_CHECKER,
    )
    assert set(CHOOSABLE_VALIDATOR_TYPES) == set(ProblemValidatorType)


@pytest.mark.parametrize("strategy", list(ProblemValidatorType), ids=lambda strategy: strategy.value)
def test_each_strategy_resolves_from_its_stored_value(strategy: ProblemValidatorType) -> None:
    assert resolve_validator_choice(strategy.value) is strategy


@pytest.mark.parametrize("raw", ["", "bogus", "Checker", "STANDARD", " checker", "output_checker"])
def test_anything_else_is_unknown(raw: str) -> None:
    with pytest.raises(UnknownValidatorChoiceError):
        resolve_validator_choice(raw)
