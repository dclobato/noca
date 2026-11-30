#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

from typing import Literal

from shared.enumerations import TERMINAL_JUDGMENT_STATUSES, JudgmentStatus
from web.models.submission import Submission, SubmissionJudgment


def get_active_judgment(submission: Submission) -> SubmissionJudgment | None:
    """Return the latest non-superseded, non-failed judgment for a submission.

    Args:
        submission: Submission whose judgments should be evaluated.

    Returns:
        The newest active judgment, or ``None`` when no active judgment exists.
    """
    problem = vars(submission).get("problem")
    candidates = [
        judgment
        for judgment in submission.judgments
        if judgment.status not in {JudgmentStatus.SUPERSEDED, JudgmentStatus.FAILED}
        and (problem is None or judgment.test_data_generation in (None, problem.artifact_generation))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda judgment: judgment.created_at)


def get_current_judgment(submission: Submission) -> SubmissionJudgment | None:
    """Return the newest judgment a rejudge has not superseded, ``FAILED`` included.

    Unlike :func:`get_active_judgment`, an internal failure still counts: this is
    the judgment the review page and the recovery flow act on. Ties on
    ``created_at`` are broken by ``id`` so the choice is deterministic.

    Args:
        submission: Submission with its judgments loaded.

    Returns:
        The current judgment, or ``None`` when every judgment was superseded.
    """
    candidates = [judgment for judgment in submission.judgments if judgment.status != JudgmentStatus.SUPERSEDED]
    if not candidates:
        return None
    return max(candidates, key=lambda judgment: (judgment.created_at, judgment.id))


def is_held_judgment(judgment: SubmissionJudgment) -> bool:
    """Return whether the judge gave up on a non-terminal judgment and awaits an operator."""
    return judgment.held_at is not None and judgment.status not in TERMINAL_JUDGMENT_STATUSES


def judgment_operational_state(judgment: SubmissionJudgment | None) -> Literal["held", "retrying", "failed"] | None:
    """Describe the recovery state of a judgment for staff.

    Args:
        judgment: The current judgment, if any.

    Returns:
        ``"failed"`` for an internal failure that ended without a verdict (a problem
        defect staff must fix), ``"held"`` once the attempt budget is spent,
        ``"retrying"`` while a non-terminal judgment is recovering from an
        infrastructure failure, and ``None`` otherwise. Never a verdict: no state
        here is visible to teams.
    """
    if judgment is None:
        return None
    if judgment.status == JudgmentStatus.FAILED:
        return "failed" if judgment.final_verdict is None else None
    if judgment.status in TERMINAL_JUDGMENT_STATUSES:
        return None
    if is_held_judgment(judgment):
        return "held"
    if judgment.last_operational_reason is not None:
        return "retrying"
    return None
