#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Input and output types of the similarity reading.

Every identifier is an opaque string, as in the similarity engine. A pair of
participants is always identified in the engine's canonical order,
``participant_low < participant_high`` by plain string comparison, whatever
order the participants are displayed in.

No type carries source code. Outputs name submissions only by identifier; the
caller decides who may open them. Nothing here orders two submissions in time
or says who copied from whom.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

DEFAULT_THRESHOLD = 0.9


class ComparisonState(StrEnum):
    """Whether a pair of participants was compared at all.

    ``NO_COMPARISON`` is not a score of zero: the two never had comparable
    attempts. A compared pair may well score zero.
    """

    COMPARED = "compared"
    NO_COMPARISON = "no_comparison"


class MinimumProblemsMode(StrEnum):
    """How the minimum number of problems (N) was chosen."""

    AUTO = "auto"
    MANUAL = "manual"


class ScaleState(StrEnum):
    """What the color scale of one problem can show.

    ``NO_CONTRAST`` means the median score is exactly 1.0: the scale has no
    range and every cell is neutral. ``NO_DATA`` means there is no compared
    pair, so there is no median.
    """

    CONTRAST = "contrast"
    NO_CONTRAST = "no_contrast"
    NO_DATA = "no_data"


@dataclass(frozen=True, slots=True)
class Participant:
    """One member of the universe the scores are read against.

    Attributes:
        participant_id: Stable identifier.
        sort_key: Opaque display key chosen by the caller, a name for example.
            Only compared; ties are broken by ``participant_id``.
    """

    participant_id: str
    sort_key: str = ""


@dataclass(frozen=True, slots=True)
class Problem:
    """One problem of the grouper being read.

    Attributes:
        problem_id: Stable identifier. For an unavailable problem it is whatever
            key the caller still holds for it; the library never invents one.
        sort_key: Opaque display key, a zero-padded position for example. Only
            compared; ties are broken by ``problem_id``.
        available: False for a problem whose results no longer exist (purged).
            It is listed, never selected, and has no scores or statistics.
    """

    problem_id: str
    sort_key: str = ""
    available: bool = True


@dataclass(frozen=True, slots=True)
class PairScoreInput:
    """The stored score of one participant pair on one problem.

    The field names are those of the engine's ``PairScore``. Either participant
    order is accepted; the witnesses follow their participants when the pair is
    put in canonical order.

    Attributes:
        problem_id: The problem compared.
        participant_low: One participant of the pair.
        participant_high: The other participant.
        score: Raw similarity in ``[0, 1]``. Zero is a real comparison result.
        submission_low: The witness submitted by ``participant_low``.
        submission_high: The witness submitted by ``participant_high``.
    """

    problem_id: str
    participant_low: str
    participant_high: str
    score: float
    submission_low: str
    submission_high: str


@dataclass(frozen=True, slots=True)
class AttemptSize:
    """The size of one eligible attempt.

    Attributes:
        problem_id: The problem attempted.
        participant_id: Who submitted it.
        size_bytes: Source size in UTF-8 bytes.
    """

    problem_id: str
    participant_id: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class RequestedParameters:
    """The three reading parameters as a caller asked for them.

    Attributes:
        problems: Selected problem identifiers. ``None`` means the selection was
            omitted (every available problem); an empty sequence means none.
        threshold: Score a pair must reach on a problem for it to count.
        minimum_problems: N, the number of problems a pair must count on to be
            linked. ``None`` asks for the automatic value.
    """

    problems: Sequence[str] | None = None
    threshold: float = DEFAULT_THRESHOLD
    minimum_problems: int | None = None


@dataclass(frozen=True, slots=True)
class EffectiveParameters:
    """The normalized parameters a reading was computed with.

    Attributes:
        selected_problems: The selection, in problem order, without duplicates.
        threshold: The threshold, as a float.
        minimum_problems_mode: Automatic or manual; a manual N stays manual
            after it is capped.
        minimum_problems_requested: The manual N as asked, ``None`` in automatic
            mode.
        minimum_problems: The N in effect, or ``None`` when fewer than two
            problems are selected and N does not apply.
        groups_applicable: False when fewer than two problems are selected; no
            group is formed then.
    """

    selected_problems: tuple[str, ...]
    threshold: float
    minimum_problems_mode: MinimumProblemsMode
    minimum_problems_requested: int | None
    minimum_problems: int | None
    groups_applicable: bool


@dataclass(frozen=True, slots=True)
class ProblemCell:
    """One pair of participants on one problem.

    Attributes:
        participant_low: The participant that sorts first as a string.
        participant_high: The participant that sorts last as a string.
        state: Whether the pair was compared on this problem.
        score: The raw score, ``None`` without a comparison.
        intensity: Position on the color scale in ``[0, 1]``; ``0.0`` is the
            neutral color. See ``scale_intensity``.
        submission_low: Witness of ``participant_low``, ``None`` without a
            comparison.
        submission_high: Witness of ``participant_high``, ``None`` without a
            comparison.
    """

    participant_low: str
    participant_high: str
    state: ComparisonState
    score: float | None
    intensity: float
    submission_low: str | None
    submission_high: str | None


@dataclass(frozen=True, slots=True)
class ProblemReading:
    """The matrix and the context of one problem.

    Produced for every problem, whether or not it is selected.

    Attributes:
        problem_id: The problem.
        available: False for a purged problem, which has no cell or statistic.
        selected: Whether the problem counts towards the aggregate and groups.
        median_score: Median of the compared pairs' scores, ``None`` when there
            is none. Never zero for lack of data.
        typical_size_bytes: Median size of the universe's eligible attempts in
            UTF-8 bytes, ``None`` when there is none.
        scale_state: What the color scale can show.
        cells: Every unordered pair of the universe, in display order.
    """

    problem_id: str
    available: bool
    selected: bool
    median_score: float | None
    typical_size_bytes: float | None
    scale_state: ScaleState
    cells: tuple[ProblemCell, ...]


@dataclass(frozen=True, slots=True)
class AggregatePair:
    """How often one pair reached the threshold on the selected problems.

    Attributes:
        participant_low: The participant that sorts first as a string.
        participant_high: The participant that sorts last as a string.
        state: ``NO_COMPARISON`` when the pair was compared on none of the
            selected problems.
        count: Selected problems where the pair was compared and scored at
            least the threshold; ``None`` without any comparison, which is
            different from zero.
        compared_problems: Selected problems where the pair was compared.
        matched_problems: The problems counted, in problem order.
    """

    participant_low: str
    participant_high: str
    state: ComparisonState
    count: int | None
    compared_problems: int
    matched_problems: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EdgeEvidence:
    """One problem on which a linked pair reached the threshold.

    Attributes:
        problem_id: The problem.
        score: The raw score there.
        submission_low: Witness of the edge's ``participant_low``.
        submission_high: Witness of the edge's ``participant_high``.
    """

    problem_id: str
    score: float
    submission_low: str
    submission_high: str


@dataclass(frozen=True, slots=True)
class SupportEdge:
    """A pair whose count reached N, which is what holds a group together.

    Attributes:
        participant_low: The participant that sorts first as a string.
        participant_high: The participant that sorts last as a string.
        count: The pair's count, at least N.
        evidence: The counted problems, in problem order.
    """

    participant_low: str
    participant_high: str
    count: int
    evidence: tuple[EdgeEvidence, ...]


@dataclass(frozen=True, slots=True)
class Group:
    """A connected component of at least two participants.

    A group is not a clique: two members may share no edge and be linked only
    through others. ``edges`` lists exactly the pairs that are linked.

    Attributes:
        members: The participants, in display order.
        edges: The pairs that reached N, in display order.
    """

    members: tuple[str, ...]
    edges: tuple[SupportEdge, ...]


@dataclass(frozen=True, slots=True)
class SimilarityReading:
    """Everything a reader needs for one set of parameters.

    Attributes:
        parameters: The normalized parameters.
        participants: The universe in display order: each group's members
            together, then the participants in no group. Rows and columns of
            every matrix follow it.
        problems: One reading per problem, in problem order.
        aggregate: Every unordered pair of the universe, in display order.
        groups: The groups, largest first. Empty when N does not apply.
    """

    parameters: EffectiveParameters
    participants: tuple[str, ...]
    problems: tuple[ProblemReading, ...]
    aggregate: tuple[AggregatePair, ...]
    groups: tuple[Group, ...]
