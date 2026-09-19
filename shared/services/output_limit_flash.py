#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Flash adaptation for shared output-limit advisories."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from fastapi_flash import FlashCategory

from shared.services.output_limit_advisory import OutputLimitAdvisory


def flash_output_limit_advisories(flash: Callable[[str, str], None], advisories: Iterable[OutputLimitAdvisory]) -> None:
    """Flash every advisory with the standard warning category."""
    for advisory in advisories:
        flash(advisory.message, FlashCategory.WARNING)
