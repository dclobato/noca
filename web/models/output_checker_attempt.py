#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM read model of a Contest judgment's output-checker attempts (#8).

A judgment keeps the checker attempts of its last executed case only, at most
two rows; the autojudge writes them through Core. Kept apart from
:mod:`web.models.submission` to hold that module's size down.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from shared.db_schema import submission_output_checker_attempts as submission_output_checker_attempts_table
from web.database import Base

if TYPE_CHECKING:
    from web.models.submission import SubmissionJudgment


class SubmissionOutputCheckerAttempt(Base):
    """Bounded diagnostics of one output-checker process attempt."""

    __table__ = submission_output_checker_attempts_table

    id: Mapped[str]
    judgment_id: Mapped[str]
    test_case_ordinal: Mapped[int]
    attempt_number: Mapped[int]
    exit_code: Mapped[int | None]
    exit_signal: Mapped[int | None]
    wall_time_ms: Mapped[int | None]
    memory_kb: Mapped[int | None]
    stdout_bytes: Mapped[int | None]
    stdout_excerpt: Mapped[str]
    stdout_truncated: Mapped[bool]
    stderr_excerpt: Mapped[str]
    checker_verdict: Mapped[str | None]
    failure_reason: Mapped[str | None]
    created_at: Mapped[datetime]

    judgment: Mapped[SubmissionJudgment] = relationship(
        "SubmissionJudgment",
        back_populates="output_checker_attempts",
    )
