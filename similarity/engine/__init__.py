#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The similarity engine's public contract.

Import from here. The submodules are an implementation detail.
"""

from similarity.engine.analysis import analyze, engine_version
from similarity.engine.dolos_output import DOLOS_PARAMETERS
from similarity.engine.dolos_runner import VALIDATED_DOLOS_VERSION
from similarity.engine.errors import (
    DolosOutputError,
    DolosProcessError,
    DolosTimeoutError,
    DolosUnavailableError,
    InvalidInputError,
    SimilarityEngineError,
)
from similarity.engine.languages import DOLOS_PARSER_BY_LANGUAGE_ID, SUPPORTED_LANGUAGE_IDS
from similarity.engine.types import (
    ENGINE_ADAPTER_VERSION,
    AnalysisResult,
    EngineInfo,
    PairScore,
    SourceRecord,
)

__all__ = [
    "DOLOS_PARAMETERS",
    "DOLOS_PARSER_BY_LANGUAGE_ID",
    "ENGINE_ADAPTER_VERSION",
    "SUPPORTED_LANGUAGE_IDS",
    "VALIDATED_DOLOS_VERSION",
    "AnalysisResult",
    "DolosOutputError",
    "DolosProcessError",
    "DolosTimeoutError",
    "DolosUnavailableError",
    "EngineInfo",
    "InvalidInputError",
    "PairScore",
    "SimilarityEngineError",
    "SourceRecord",
    "analyze",
    "engine_version",
]
