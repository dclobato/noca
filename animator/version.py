#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The animator's own release version, resolved once at import.

The lookup lives here rather than in ``animator.main`` because three unrelated
callers need it -- the startup banner and template global, the ``/health`` body,
and the control-client compatibility gate -- and a dependency importing the
application module would close an import cycle.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Final


def _resolve() -> str:
    """Read this animator's version from its installed distribution metadata.

    Returns:
        The distribution version, or ``"dev"`` in a source checkout with no
        installed metadata. Nothing can be compared against ``"dev"``, which the
        compatibility gate treats as "do not enforce" rather than as a mismatch.
    """
    try:
        return version("noca-animator")
    except PackageNotFoundError:
        return "dev"


SERVER_VERSION: Final[str] = _resolve()
