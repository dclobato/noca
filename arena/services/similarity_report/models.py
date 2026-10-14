#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""View models of the Arena similarity report.

Nothing here carries source code except :class:`PairEvidence`, which exists only
for the authorized pair screen. The aggregate, matrix and per-problem models name
submissions by nothing at all: the pair URL is the only way to reach evidence,
and it is authorized again at its destination.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from shared.services.similarity_reading import SimilarityReading


class ReportState(StrEnum):
    """What the report can show for a closed problem set.

    ``AWAITING_ANALYSIS`` is a closed list the worker has not published yet (no
    frozen composition or no run); ``UNAVAILABLE`` is a failed analysis;
    ``EMPTY`` is a completed analysis that stored no pair at all; ``AVAILABLE``
    has pairs to read.
    """

    AWAITING_ANALYSIS = "awaiting_analysis"
    UNAVAILABLE = "unavailable"
    EMPTY = "empty"
    AVAILABLE = "available"


@dataclass(frozen=True, slots=True)
class FrozenProblemRow:
    """One problem of the set's frozen composition.

    Attributes:
        key: Historical problem key, kept after a purge.
        problem_id: Live problem id, ``None`` once the problem was purged.
        arena_number: Public number recorded at freeze time.
        title: Title recorded at freeze time.
    """

    key: str
    problem_id: str | None
    arena_number: int
    title: str

    @property
    def reading_id(self) -> str:
        """The identifier the shared reading uses: the live id, else the key."""
        return self.problem_id if self.problem_id is not None else self.key

    @property
    def available(self) -> bool:
        """Whether the problem still exists and has results."""
        return self.problem_id is not None


@dataclass(frozen=True, slots=True)
class UnsupportedLanguage:
    """A language found in the analysed set that has no comparison parser.

    Attributes:
        language_id: Registry key of the language.
        name: Display name of the language.
        submissions: Set-tied submissions in that language, whoever sent them.
    """

    language_id: str
    name: str
    submissions: int


@dataclass(frozen=True, slots=True)
class AnalysisInfo:
    """What the stored run says about its analysis.

    Attributes:
        status: ``completed`` or ``failed``.
        finished_at: When the run was published.
        dolos_version: Engine version, ``None`` for a failed run.
        analyzed_submission_count: Submissions loaded, whoever submitted them.
        unsupported_submission_count: Loaded submissions in an unsupported
            language. Refers to the analysed set; enrolment never filters it.
        failure_code: Engine error class of a failed run.
        pair_count: Stored pair rows, whoever the participants are.
        unsupported_languages: The languages behind ``unsupported_submission_count``,
            read from the set's submissions now, most frequent first. They
            describe the analysed set and never depend on enrolment.
    """

    status: str
    finished_at: datetime
    dolos_version: str | None
    analyzed_submission_count: int
    unsupported_submission_count: int
    failure_code: str | None
    pair_count: int
    unsupported_languages: tuple[UnsupportedLanguage, ...] = ()


@dataclass(frozen=True, slots=True)
class ReportScope:
    """An authorized, closed problem set and what is stored for it.

    Attributes:
        set_id: The problem set.
        class_id: Its class, already checked against the URL.
        set_name: Display name.
        state: What the report can show.
        composition: The frozen problems, in display order.
        analysis: The stored run, ``None`` while awaiting analysis.
    """

    set_id: str
    class_id: str
    set_name: str
    state: ReportState
    composition: tuple[FrozenProblemRow, ...]
    analysis: AnalysisInfo | None


@dataclass(frozen=True, slots=True)
class SimilarityReport:
    """A scope read against the current roster and the requested parameters.

    Attributes:
        scope: The authorized scope.
        reading: The shared reading, ``None`` unless the report is available.
        names: Display name of every participant of the reading.
        submission_times: ``created_at`` of the witnesses that sustain a group
            edge, by submission id. Used only to say which side was registered
            first; the identifiers themselves never leave the server.
    """

    scope: ReportScope
    reading: SimilarityReading | None
    names: dict[str, str]
    submission_times: dict[str, datetime] = field(default_factory=dict)
