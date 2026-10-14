#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Domain-neutral value types of the similarity engine.

Every identifier is an opaque string. The engine never interprets one: it only
compares them, and plain string comparison is the canonical order used for
participant pairs and for tie-breaking. A source must therefore hand over a
stable string form of each identifier.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Bump whenever a change could alter a score, a witness, or the set of emitted
# pairs for the same input: the Dolos parameters, the uncomparable-source
# policy, the tie-break, or the language map. Persisted next to the Dolos
# version so a stored result names the exact contract that produced it.
ENGINE_ADAPTER_VERSION = 1


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """One submitted source handed to the engine.

    Attributes:
        grouper_id: The unit whose submissions are compared with each other.
        participant_id: Who submitted; never compared with itself.
        problem_id: The problem the source answers.
        language_id: NOCA language key, e.g. ``python3``.
        submission_id: Unique identifier of this source across the whole input.
        source_code: The source text. Parsed, never compiled or executed.
    """

    grouper_id: str
    participant_id: str
    problem_id: str
    language_id: str
    submission_id: str
    source_code: str


@dataclass(frozen=True, slots=True)
class PairScore:
    """The highest score of one participant pair on one problem.

    ``participant_low < participant_high`` in string order, and each witness is
    the submission of the participant on the same side.

    Attributes:
        grouper_id: The grouper both participants belong to.
        problem_id: The problem compared.
        participant_low: The participant that sorts first.
        participant_high: The participant that sorts last.
        score: Dolos similarity in ``[0, 1]``. Zero is a real comparison result.
        submission_low: The witness submitted by ``participant_low``.
        submission_high: The witness submitted by ``participant_high``.
        language_id: The language both witnesses are written in.
    """

    grouper_id: str
    problem_id: str
    participant_low: str
    participant_high: str
    score: float
    submission_low: str
    submission_high: str
    language_id: str


@dataclass(frozen=True, slots=True)
class EngineInfo:
    """What produced a result, for the persisted run record.

    Attributes:
        dolos_version: The version the Dolos CLI reported.
        adapter_version: ``ENGINE_ADAPTER_VERSION`` at analysis time.
        parameters: The effective Dolos configuration, by Dolos property name,
            verified against every run's ``metadata.csv``.
    """

    dolos_version: str
    adapter_version: int
    parameters: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    """The complete outcome of one successful analysis.

    A participant pair absent from ``pairs`` has no comparison: the two never
    submitted comparable sources in a common supported language. That is
    different from a pair present with score zero.

    Attributes:
        pairs: One entry per grouper, problem and participant pair, ordered by
            those keys.
        uncomparable_submission_ids: Analyzed submissions that yielded no
            fingerprint and therefore took part in no comparison, sorted.
        unsupported_submission_ids: Submissions set aside because their
            language has no parser, sorted.
        engine: The engine version and configuration.
    """

    pairs: tuple[PairScore, ...]
    uncomparable_submission_ids: tuple[str, ...]
    unsupported_submission_ids: tuple[str, ...]
    engine: EngineInfo
