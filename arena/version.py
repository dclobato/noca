#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena's own release version, resolved once at import.

The lookup lives here rather than in ``arena.main`` because services need it too
-- problem printouts carry it in their footer -- and a service importing the
application module would close an import cycle.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Final


def _resolve() -> str:
    """Read Arena's version from its installed distribution metadata.

    Returns:
        The distribution version, or ``"dev"`` in a source checkout with no
        installed metadata.
    """
    try:
        return version("noca-arena")
    except PackageNotFoundError:
        return "dev"


APP_VERSION: Final[str] = _resolve()
