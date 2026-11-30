#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The languages whose submissions take part in a similarity comparison.

The engine package accepts only the standard library, so it keeps its own
parser map (``similarity.engine.languages``); this set is what Arena and Web
read to know which attempts are eligible without depending on the worker. A test
asserts both lists name exactly the same keys, so they cannot drift.
"""

from __future__ import annotations

SUPPORTED_LANGUAGE_IDS: frozenset[str] = frozenset({"python3", "pypy3", "gcc-c17", "gcc-cpp23", "c-sharp", "java"})
