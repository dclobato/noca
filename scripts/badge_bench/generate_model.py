#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Seeded, streaming row model of the synthetic badge corpus.

One ``random.Random(seed)`` drives everything in a fixed order, so the same seed
and parameters always produce the same rows. Entities (users, problems, classes,
sets, ...) are small and built up front; submissions and judgments -- the bulk --
are yielded as a stream and never held whole.

:meth:`Emitter.emit` turns one planned submission into its submission row and
judgment rows. Unless the caller asks for a clean judgment it rolls the judgment
*shape*: unjudged, pending, failed, rejudged (superseded row + newer one), two
non-superseded judgments tied on ``created_at``, or a superseded row tied at the
active timestamp -- the cases where the badge loaders' judgment selections differ.
"""

from __future__ import annotations

import random
import uuid
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import accumulate

from .scenarios import ScenarioParams

USER_COLUMNS = ("id", "nome", "username", "email_normalizado", "password_hash", "country_code", "subdivision_code")
PROBLEM_COLUMNS = ("id", "title", "owner_id", "problem_statement", "validator_type", "enabled")
CATEGORY_COLUMNS = ("id", "name", "slug")
CATEGORY_MAP_COLUMNS = ("problem_id", "category_id")
CLASS_COLUMNS = ("id", "name", "teacher_id", "starts_on", "finishes_on")
MEMBERSHIP_COLUMNS = ("class_id", "user_id", "event_date", "status")
SET_COLUMNS = ("id", "class_id", "name", "starts_on", "deadline")
SET_LINK_COLUMNS = ("problem_set_id", "problem_id")
SUBMISSION_COLUMNS = (
    "id",
    "user_id",
    "problem_id",
    "language_id",
    "source_code",
    "source_hash",
    "source_size_bytes",
    "problem_set_id",
    "created_at",
)
JUDGMENT_COLUMNS = (
    "id",
    "submission_id",
    "status",
    "autojudge_verdict",
    "final_verdict",
    "max_wall_time_ms",
    "max_memory_kb",
    "finished_at",
    "created_at",
)

# (country_code, subdivision_code): UTC fallback, fixed offsets, DST zones, a
# country resolved through pytz rather than the explicit table.
TIMEZONES: tuple[tuple[str | None, str | None], ...] = (
    (None, None),
    ("BR", "BR-SP"),
    ("BR", "BR-AM"),
    ("US", "US-CA"),
    ("NZ", None),
    ("PT", None),
    ("RU", None),
    ("JP", None),
)
FAIL_VERDICTS = ("WA", "CE", "TLE", "RE", "PE", "MLE", "OLE")
FAIL_WEIGHTS = tuple(accumulate((50, 12, 12, 10, 6, 5, 5)))
FLIP = {"AC": "WA"}

SubmissionRow = tuple[object, ...]
JudgmentRow = tuple[object, ...]


@dataclass
class Corpus:
    """The entity tables of one corpus; submissions are streamed separately."""

    users: list[tuple[object, ...]] = field(default_factory=list)
    problems: list[tuple[object, ...]] = field(default_factory=list)
    categories: list[tuple[object, ...]] = field(default_factory=list)
    category_map: list[tuple[object, ...]] = field(default_factory=list)
    classes: list[tuple[object, ...]] = field(default_factory=list)
    memberships: list[tuple[object, ...]] = field(default_factory=list)
    sets: list[tuple[object, ...]] = field(default_factory=list)
    set_links: list[tuple[object, ...]] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)


class Emitter:
    """Owns the random stream, id generation, and submission/judgment emission."""

    def __init__(self, params: ScenarioParams, seed: int, now: datetime) -> None:
        """Seed the stream for ``params`` with history ending at ``now``."""
        self.params = params
        self.rng = random.Random(seed)
        self.now = now
        self.start = now - timedelta(days=30 * params.months)

    def new_id(self) -> str:
        """Return a deterministic UUID string drawn from the seeded stream."""
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def fail_verdict(self) -> str:
        """Draw a non-Accepted verdict from the configured mix."""
        return FAIL_VERDICTS[bisect_right(FAIL_WEIGHTS, self.rng.random() * FAIL_WEIGHTS[-1])]

    def _metrics(self, verdict: str | None) -> tuple[int | None, int | None]:
        """Draw wall time and memory for a finished judgment."""
        if verdict in (None, "CE") or self.rng.random() < self.params.metrics_null_rate:
            return None, None
        return int(self.rng.lognormvariate(4.0, 1.0)) + 1, int(self.rng.lognormvariate(9.0, 0.6)) + 64

    def _shape(self) -> str:
        """Roll the judgment shape of one submission."""
        p, roll = self.params, self.rng.random()
        for shape, rate in (
            ("unjudged", p.unjudged_rate),
            ("pending", p.pending_rate),
            ("failed", p.failed_rate),
            ("rejudge", p.rejudge_rate),
            ("tie", p.tie_rate),
            ("superseded_tie", p.superseded_tie_rate),
        ):
            if roll < rate:
                return shape
            roll -= rate
        return "clean"

    def emit(
        self,
        user_id: str,
        problem_id: str,
        language_id: str,
        set_id: str | None,
        created_at: datetime,
        verdict: str,
        *,
        shape: str | None = None,
        metrics: tuple[int | None, int | None] | None = None,
    ) -> tuple[SubmissionRow, list[JudgmentRow]]:
        """Return one submission row and its judgment rows.

        Args:
            user_id: Submitter.
            problem_id: Problem.
            language_id: Language id.
            set_id: Problem set the submission was made through, or None.
            created_at: Submission time (UTC-aware).
            verdict: The verdict the active DONE judgment carries.
            shape: Force a judgment shape (``clean`` for fixtures); rolled when None.
            metrics: Force ``(wall_ms, memory_kb)`` of the active judgment.

        Returns:
            ``(submission_row, judgment_rows)`` in ``SUBMISSION_COLUMNS`` /
            ``JUDGMENT_COLUMNS`` order.
        """
        submission_id = self.new_id()
        digest = uuid.UUID(submission_id).hex * 2
        submission = (submission_id, user_id, problem_id, language_id, "// bench", digest, 8, set_id, created_at)
        shape = shape or self._shape()
        judged_at = created_at + timedelta(seconds=self.rng.randint(1, 30))
        finished = judged_at + timedelta(seconds=self.rng.randint(1, 20))
        wall, memory = metrics if metrics is not None else self._metrics(verdict)

        def done(at: datetime, value: str, wall_ms: int | None, memory_kb: int | None) -> JudgmentRow:
            return (
                self.new_id(),
                submission_id,
                "DONE",
                value,
                value,
                wall_ms,
                memory_kb,
                at + timedelta(seconds=5),
                at,
            )

        if shape == "unjudged":
            return submission, []
        if shape == "pending":
            status = "QUEUED" if self.rng.random() < 0.5 else "JUDGING"
            return submission, [(self.new_id(), submission_id, status, None, None, None, None, None, judged_at)]
        if shape == "failed":
            return submission, [(self.new_id(), submission_id, "FAILED", None, None, None, None, finished, judged_at)]
        if shape == "rejudge":
            old = self.fail_verdict() if verdict == "AC" else "AC"
            rejudged_at = min(judged_at + timedelta(days=self.rng.randint(1, 60)), self.now - timedelta(hours=1))
            rejudged_at = max(rejudged_at, judged_at + timedelta(seconds=1))
            superseded = (self.new_id(), submission_id, "SUPERSEDED", old, old, None, None, finished, judged_at)
            return submission, [superseded, done(rejudged_at, verdict, wall, memory)]
        if shape == "tie":
            other = FLIP.get(verdict, "AC")
            return submission, [done(judged_at, verdict, wall, memory), done(judged_at, other, *self._metrics(other))]
        if shape == "superseded_tie":
            other = FLIP.get(verdict, "AC")
            superseded = (self.new_id(), submission_id, "SUPERSEDED", other, other, None, None, finished, judged_at)
            return submission, [done(judged_at, verdict, wall, memory), superseded]
        return submission, [done(judged_at, verdict, wall, memory)]


def zipf_cumulative(size: int, exponent: float) -> list[float]:
    """Return cumulative Zipf weights for ranks ``1..size``."""
    return list(accumulate(1.0 / (rank**exponent) for rank in range(1, size + 1)))


def zipf_pick(rng: random.Random, cumulative: list[float]) -> int:
    """Draw an index from cumulative weights in O(log n)."""
    return min(bisect_right(cumulative, rng.random() * cumulative[-1]), len(cumulative) - 1)
