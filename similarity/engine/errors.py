#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Typed failures of the similarity engine.

An analysis either returns a complete result or raises one of these; it never
returns a partial one. Messages are safe to log and to persist: they carry
counts, exit statuses and internal file names, and never source text, Dolos
output, or a participant or submission identifier.
"""

from __future__ import annotations


class SimilarityEngineError(Exception):
    """Base class of every failure the engine raises."""


class InvalidInputError(SimilarityEngineError):
    """The records or arguments handed to the engine violate its contract."""


class DolosUnavailableError(SimilarityEngineError):
    """The Dolos executable is missing, unusable, or not the validated version."""


class DolosProcessError(SimilarityEngineError):
    """Dolos exited with a non-zero status, which includes a parser failure."""


class DolosTimeoutError(SimilarityEngineError):
    """Dolos did not finish within the caller's timeout and was killed."""


class DolosOutputError(SimilarityEngineError):
    """Dolos finished but its report is malformed, incomplete or inconsistent."""
