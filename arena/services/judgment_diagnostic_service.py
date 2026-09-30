#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Prevent judge infrastructure diagnostics from reaching participant views."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

_INTERNAL_ERROR_PREFIXES = ("Internal judge error:", "Custom validator compilation failed:")
_INTERNAL_COMPILE_PREFIXES = ("Internal judge error during compilation:", "Compile image '")
_SECRETS_MANAGER_SIGNATURE = "EncryptedString: SecretsManager has not been initialised"
_SAFE_UNAVAILABLE_MESSAGE = "Judging is temporarily unavailable. An administrator has been notified."
_SAFE_HELD_MESSAGE = "Judging is waiting for administrator repair. No verdict has been assigned."


@dataclass(frozen=True)
class VisibleJudgmentDiagnostics:
    """Compile and judge messages safe for a participant or teacher."""

    compile_log: str | None
    error_message: str | None


def participant_compile_log(compile_log: str | None) -> str | None:
    """Hide only compile logs written by historical infrastructure failures."""
    if compile_log is not None and (
        compile_log.startswith(_INTERNAL_COMPILE_PREFIXES) or _SECRETS_MANAGER_SIGNATURE in compile_log
    ):
        return None
    return compile_log


def participant_judgment_diagnostics(
    *,
    compile_log: str | None,
    error_message: str | None,
    held_at: datetime | None,
) -> VisibleJudgmentDiagnostics:
    """Return participant-safe diagnostics while preserving real compiler output.

    The legacy checks are intentionally anchored to exact formats previously
    written by autojudge. Arbitrary compiler text containing words such as
    ``error`` or ``Docker`` remains contestant-visible.
    """
    if held_at is not None:
        return VisibleJudgmentDiagnostics(None, _SAFE_HELD_MESSAGE)

    internal_error = error_message is not None and (
        error_message.startswith(_INTERNAL_ERROR_PREFIXES) or _SECRETS_MANAGER_SIGNATURE in error_message
    )
    return VisibleJudgmentDiagnostics(
        participant_compile_log(compile_log),
        _SAFE_UNAVAILABLE_MESSAGE if internal_error else error_message,
    )
