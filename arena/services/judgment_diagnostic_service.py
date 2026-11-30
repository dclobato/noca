#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Prevent judge infrastructure diagnostics from reaching participant views."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from shared.services.checker_attempt_view import INTERNAL_JUDGING_FAILURE_MESSAGE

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
    checker_internal_failure: bool = False,
) -> VisibleJudgmentDiagnostics:
    """Return participant-safe diagnostics while preserving real compiler output.

    The legacy checks are intentionally anchored to exact formats previously
    written by autojudge. Arbitrary compiler text containing words such as
    ``error`` or ``Docker`` remains contestant-visible.

    An output checker's internal failure (#15) is recognized from the judgment
    and its results, never from the message text: the autojudge stores a staff
    summary such as "The output checker reported a contract error (exit code
    3)." as the error message, which a viewer without authority over the
    problem must not read.

    Args:
        compile_log: The judgment's compile log.
        error_message: The judgment's error message.
        held_at: When the judgment was held for operator repair, if it was.
        checker_internal_failure: The output checker failed internally on this
            judgment and the viewer does not manage the problem.

    Returns:
        VisibleJudgmentDiagnostics: What the viewer may read.
    """
    if held_at is not None:
        return VisibleJudgmentDiagnostics(None, _SAFE_HELD_MESSAGE)
    if checker_internal_failure:
        return VisibleJudgmentDiagnostics(participant_compile_log(compile_log), INTERNAL_JUDGING_FAILURE_MESSAGE)

    internal_error = error_message is not None and (
        error_message.startswith(_INTERNAL_ERROR_PREFIXES) or _SECRETS_MANAGER_SIGNATURE in error_message
    )
    return VisibleJudgmentDiagnostics(
        participant_compile_log(compile_log),
        _SAFE_UNAVAILABLE_MESSAGE if internal_error else error_message,
    )
