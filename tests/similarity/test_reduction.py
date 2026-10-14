#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The pure reduction from file-pair scores to one score per participant pair."""

from __future__ import annotations

import random

from similarity.engine.dolos_output import DolosReport
from similarity.engine.reduction import merge_best, reduce_partition, uncomparable_submissions
from similarity.engine.types import PairScore, SourceRecord
from tests.similarity.conftest import record


def _report(
    records: list[SourceRecord],
    scores: dict[tuple[str, str], float],
    *,
    empty: frozenset[str] = frozenset(),
) -> tuple[list[str], DolosReport]:
    """Build a report addressing files by submission id instead of position."""
    names = [f"file-{item.submission_id}" for item in records]
    name_of = {item.submission_id: name for item, name in zip(records, names, strict=True)}
    keyed = {}
    for (first, second), score in scores.items():
        left, right = sorted((name_of[first], name_of[second]))
        keyed[(left, right)] = score
    counts = {name: 0 if item.submission_id in empty else 7 for item, name in zip(records, names, strict=True)}
    return names, DolosReport(kgram_counts=counts, scores=keyed)


def _only(pairs: dict[tuple[str, str, str, str], PairScore]) -> PairScore:
    assert len(pairs) == 1
    return next(iter(pairs.values()))


def test_the_highest_score_among_all_attempt_combinations_wins() -> None:
    """Three attempts against two is six candidates; the best one is kept."""
    records = [
        record("a1", "alice", "x"),
        record("a2", "alice", "x"),
        record("a3", "alice", "x"),
        record("b1", "bob", "x"),
        record("b2", "bob", "x"),
    ]
    names, report = _report(
        records,
        {("a1", "b1"): 0.2, ("a2", "b1"): 0.4, ("a3", "b2"): 0.9, ("a1", "b2"): 0.3},
    )

    pair = _only(reduce_partition(names, records, report))

    assert (pair.score, pair.submission_low, pair.submission_high) == (0.9, "a3", "b2")
    assert (pair.participant_low, pair.participant_high) == ("alice", "bob")


def test_a_participant_is_never_compared_with_itself() -> None:
    """Two attempts by one participant score 1.0 with each other and produce nothing."""
    records = [record("a1", "alice", "x"), record("a2", "alice", "x")]
    names, report = _report(records, {("a1", "a2"): 1.0})

    assert reduce_partition(names, records, report) == {}


def test_the_pair_is_canonical_whatever_the_input_order() -> None:
    """The participant that sorts first is always the low side, with its own witness."""
    records = [record("s9", "zoe", "x"), record("s1", "adam", "x")]
    names, report = _report(records, {("s9", "s1"): 0.5})

    pair = _only(reduce_partition(names, records, report))

    assert (pair.participant_low, pair.submission_low) == ("adam", "s1")
    assert (pair.participant_high, pair.submission_high) == ("zoe", "s9")


def test_a_tie_keeps_the_smallest_witness_tuple() -> None:
    """Equal maxima are broken by the low participant's submission, then the high one's."""
    records = [
        record("a2", "alice", "x"),
        record("a1", "alice", "x"),
        record("b2", "bob", "x"),
        record("b1", "bob", "x"),
    ]
    names, report = _report(
        records,
        {("a2", "b1"): 0.8, ("a1", "b2"): 0.8, ("a1", "b1"): 0.1, ("a2", "b2"): 0.8},
    )

    pair = _only(reduce_partition(names, records, report))

    assert (pair.score, pair.submission_low, pair.submission_high) == (0.8, "a1", "b2")


def test_a_maximum_of_zero_is_a_result_with_deterministic_witnesses() -> None:
    """No shared fingerprint anywhere is a zero, attributed to the smallest witness tuple."""
    records = [record("a2", "alice", "x"), record("a1", "alice", "x"), record("b1", "bob", "x")]
    names, report = _report(records, {})

    pair = _only(reduce_partition(names, records, report))

    assert (pair.score, pair.submission_low, pair.submission_high) == (0.0, "a1", "b1")


def test_a_source_without_fingerprints_takes_part_in_no_candidate() -> None:
    """Its zero is not a measurement, so it can neither win nor be a witness."""
    records = [record("a1", "alice", "x"), record("a2", "alice", "x"), record("b1", "bob", "x")]
    names, report = _report(records, {("a2", "b1"): 0.0, ("a1", "b1"): 0.0}, empty=frozenset({"a1"}))

    pair = _only(reduce_partition(names, records, report))

    assert (pair.score, pair.submission_low) == (0.0, "a2")
    assert uncomparable_submissions(names, records, report) == ["a1"]


def test_two_participants_with_only_uncomparable_sources_get_no_pair() -> None:
    """Absence, not zero: nothing was measured between them."""
    records = [record("a1", "alice", "x"), record("b1", "bob", "x"), record("c1", "carol", "x")]
    names, report = _report(records, {("b1", "c1"): 0.6}, empty=frozenset({"a1"}))

    pairs = reduce_partition(names, records, report)

    assert [(pair.participant_low, pair.participant_high) for pair in pairs.values()] == [("bob", "carol")]


def test_merging_languages_keeps_the_higher_score_and_its_language() -> None:
    """Each common language is reduced alone; the final pair is the best of them."""
    python = [record("a1", "alice", "x"), record("b1", "bob", "x")]
    java = [record("a2", "alice", "x", language="java"), record("b2", "bob", "x", language="java")]
    python_names, python_report = _report(python, {("a1", "b1"): 0.4})
    java_names, java_report = _report(java, {("a2", "b2"): 0.7})

    best: dict[tuple[str, str, str, str], PairScore] = {}
    merge_best(best, reduce_partition(python_names, python, python_report))
    merge_best(best, reduce_partition(java_names, java, java_report))

    pair = _only(best)
    assert (pair.score, pair.language_id, pair.submission_low, pair.submission_high) == (0.7, "java", "a2", "b2")


def test_a_cross_language_tie_is_broken_by_the_witness_tuple_not_by_merge_order() -> None:
    """Merging the partitions in either order yields the same witnesses."""
    python = [record("a2", "alice", "x"), record("b2", "bob", "x")]
    java = [record("a1", "alice", "x", language="java"), record("b9", "bob", "x", language="java")]
    python_names, python_report = _report(python, {("a2", "b2"): 0.5})
    java_names, java_report = _report(java, {("a1", "b9"): 0.5})
    reduced = [
        reduce_partition(python_names, python, python_report),
        reduce_partition(java_names, java, java_report),
    ]

    outcomes = []
    for order in (reduced, reduced[::-1]):
        best: dict[tuple[str, str, str, str], PairScore] = {}
        for candidates in order:
            merge_best(best, candidates)
        outcomes.append(_only(best))

    assert outcomes[0] == outcomes[1]
    assert (outcomes[0].submission_low, outcomes[0].language_id) == ("a1", "java")


def test_the_reduction_does_not_depend_on_the_order_of_the_records() -> None:
    """Shuffling the records changes neither scores nor witnesses."""
    records = [record(f"{who}{n}", who, "x") for who in ("ann", "ben", "cy", "di") for n in range(4)]
    randomizer = random.Random(302)
    ids = [item.submission_id for item in records]
    scores = {
        (first, second): randomizer.choice([0.0, 0.25, 0.5, 0.5, 0.75])
        for index, first in enumerate(ids)
        for second in ids[index + 1 :]
    }
    names, report = _report(records, scores)
    expected = reduce_partition(names, records, report)

    for _ in range(5):
        shuffled = records[:]
        randomizer.shuffle(shuffled)
        shuffled_names, shuffled_report = _report(shuffled, scores)
        assert reduce_partition(shuffled_names, shuffled, shuffled_report) == expected
