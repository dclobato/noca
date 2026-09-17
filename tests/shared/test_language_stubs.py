#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the per-language editor starter code."""

import pytest

from shared.language_configs import LanguageConfig, default_language_configs
from shared.language_stubs import default_stub_for_language_id


@pytest.mark.parametrize("config", default_language_configs(), ids=lambda config: config.id)
def test_every_registered_language_has_starter_code(config: LanguageConfig) -> None:
    """Selecting any registered language shows a non-empty skeleton in the editor."""
    assert default_stub_for_language_id(config.id).strip()


def test_unknown_language_has_no_starter_code() -> None:
    """Unregistered identifiers fall back to an empty editor."""
    assert default_stub_for_language_id("not-a-language") == ""
