#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Resolve language icon classes to locally served SVG assets."""

from __future__ import annotations

import logging
import re
from functools import cache

logger = logging.getLogger(__name__)


@cache
def language_icon_path(icon: str) -> str:
    """Return the vendor-relative SVG path for a registered icon.

    Args:
        icon: Devicon class or the custom ``noca-pypy`` class.

    Returns:
        Local SVG path. An unrecognized class falls back to the Python icon and
        logs a warning once per distinct class, so a misconfigured language is visible.
    """
    if icon == "noca-pypy":
        return "img/languages/pypy-original.svg"
    match = re.fullmatch(r"devicon-([a-z0-9]+)-[a-z-]+", icon)
    if match is None:
        logger.warning("Unrecognized language icon class %r; falling back to the Python icon", icon)
        return "img/devicon/python-original.svg"
    name = match.group(1)
    return f"img/devicon/{name}-original.svg"
