#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Typed failures that describe judge infrastructure rather than contestant code."""

from __future__ import annotations

from enum import StrEnum


class OperationalFailureReason(StrEnum):
    """Low-cardinality reasons safe for persistence and metric labels."""

    DATABASE = "database"
    DOCKER = "docker"
    ASSET_UNAVAILABLE = "asset_unavailable"
    CHECKER_STAGING = "checker_staging"
    COMPILE_TIMEOUT = "compile_timeout"
    INTERACTION = "interaction"
    MISSING_IMAGE = "missing_image"
    MISSING_LANGUAGE = "missing_language"
    POOL_EXHAUSTED = "pool_exhausted"
    POOL_SHUTDOWN = "pool_shutdown"
    UNEXPECTED = "unexpected"
    VALIDATOR_ABNORMAL_EXIT = "validator_abnormal_exit"
    VALIDATOR_COMPILE = "validator_compile"
    VALIDATOR_KILLED = "validator_killed"


class JudgeOperationalError(RuntimeError):
    """Abort a judging attempt without assigning a contestant verdict.

    Args:
        reason: Stable reason used for recovery state and metrics.
        message: Operator-facing detail written only to worker logs.
    """

    def __init__(self, reason: OperationalFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class JudgeConfigurationError(JudgeOperationalError):
    """Operational failure caused by worker configuration or missing assets."""
