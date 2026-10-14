#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The engine's parser map and the shared language set name the same keys.

The engine may import only the standard library and ``similarity``, so it keeps
its own map; readers such as the Arena report use the shared set. See
``docs/ARCHITECTURE_SIMILARITY.md`` (Languages).
"""

from __future__ import annotations

from shared.services.similarity_reading import SUPPORTED_LANGUAGE_IDS
from similarity.engine import DOLOS_PARSER_BY_LANGUAGE_ID


def test_supported_languages_match_the_engines_parser_map() -> None:
    """Adding a language to one list without the other fails here."""
    assert frozenset(DOLOS_PARSER_BY_LANGUAGE_ID) == SUPPORTED_LANGUAGE_IDS
