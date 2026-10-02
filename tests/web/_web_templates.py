#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Template environment for Web test apps.

Mirrors ``web/main.py``: Web templates resolve first, then the shared
``_partials/`` in ``shared/template``.
"""

from pathlib import Path

from fastapi.templating import Jinja2Templates

_REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_TEMPLATE_DIRS = (_REPO_ROOT / "web" / "template", _REPO_ROOT / "shared" / "template")


def web_templates() -> Jinja2Templates:
    """Build a ``Jinja2Templates`` that searches Web, then shared templates.

    Returns:
        Templates configured with the same search path as the Web app.
    """
    return Jinja2Templates(directory=list(WEB_TEMPLATE_DIRS))
