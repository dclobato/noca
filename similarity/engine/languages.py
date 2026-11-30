#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The explicit map from NOCA language keys to Dolos parsers.

Dolos is always told which parser to use; it never guesses from a file name.
A language absent from this map is unsupported, however close a parser may
look: adding one means validating it against the contract tests first.
"""

from __future__ import annotations

from types import MappingProxyType

# NOCA language key (``languages.id``) -> Dolos ``--language`` value.
DOLOS_PARSER_BY_LANGUAGE_ID = MappingProxyType(
    {
        "python3": "python",
        "pypy3": "python",
        "gcc-c17": "c",
        "gcc-cpp23": "cpp",
        "c-sharp": "c-sharp",
        "java": "java",
    }
)

SUPPORTED_LANGUAGE_IDS = frozenset(DOLOS_PARSER_BY_LANGUAGE_ID)
