#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rows for the output-checker attempt tables, valid under their CHECKs (#15)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from shared.enumerations import OutputCheckerFailureReason


def checker_attempt_row(
    owner_column: str,
    owner_id: str,
    *,
    ordinal: int,
    attempt: int = 1,
    verdict: str | None = "WA",
    reason: OutputCheckerFailureReason | None = None,
    stdout: str = "",
    stderr: str = "",
    truncated: bool = False,
    exit_code: int | None = None,
    exit_signal: int | None = None,
) -> dict[str, Any]:
    """Build one attempt row: a clean exit with ``verdict``, or a failure with ``reason``.

    A staging failure gets null process fields, as the table requires; any other
    attempt gets measurements and, for a clean exit, the matching exit code.

    Args:
        owner_column: The table's owner column (``judgment_id`` and so on).
        owner_id: The owning judgment or run.
        ordinal: The checked case.
        attempt: ``1`` or ``2``.
        verdict: ``AC``, ``WA`` or ``PE`` for a clean exit; ignored with ``reason``.
        reason: A failure reason, for an attempt without a verdict.
        stdout: Checker stdout excerpt.
        stderr: Checker stderr excerpt.
        truncated: The stdout truncation flag.
        exit_code: Overrides the derived exit code.
        exit_signal: The killing signal, for a crash.

    Returns:
        dict[str, Any]: Column values for an ``insert``.
    """
    staging = reason is OutputCheckerFailureReason.STAGING
    clean_code = None if reason is not None else {"AC": 0, "WA": 1, "PE": 2}.get(verdict or "")
    if reason is OutputCheckerFailureReason.CONTRACT_EXIT:
        clean_code = 3
    return {
        "id": str(uuid.uuid4()),
        owner_column: owner_id,
        "test_case_ordinal": ordinal,
        "attempt_number": attempt,
        "exit_code": None if staging else (exit_code if exit_code is not None else clean_code),
        "exit_signal": None if staging else exit_signal,
        "wall_time_ms": None if staging else 7,
        "memory_kb": None if staging else 2048,
        "stdout_bytes": None if staging else len(stdout.encode()),
        "stdout_excerpt": stdout,
        "stdout_truncated": truncated,
        "stderr_excerpt": stderr,
        "checker_verdict": None if reason is not None else verdict,
        "failure_reason": reason.value if reason is not None else None,
        "created_at": datetime.now(UTC),
    }
