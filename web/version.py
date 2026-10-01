#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Web's own release version, resolved once at import.

The lookup lives here rather than in ``web.main`` because services need it too
-- the problem booklet prints it on the cover -- and a service importing the
application module would close an import cycle.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Final


def _resolve() -> str:
    """Read web's version from its installed distribution metadata.

    Returns:
        The distribution version, or ``"dev"`` in a source checkout with no
        installed metadata.
    """
    try:
        return version("noca-web")
    except PackageNotFoundError:
        return "dev"


APP_VERSION: Final[str] = _resolve()
