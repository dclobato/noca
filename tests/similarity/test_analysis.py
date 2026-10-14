#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The engine end to end, against the fake Dolos.

With the fake, a source's distinct words are its fingerprints and two sources
score the Jaccard index of their word sets, so every expected score below can
be read off the sources.
"""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest

from similarity.engine import (
    DOLOS_PARAMETERS,
    ENGINE_ADAPTER_VERSION,
    DolosOutputError,
    DolosProcessError,
    DolosUnavailableError,
    InvalidInputError,
    PairScore,
    SourceRecord,
    analyze,
)
from tests.similarity.conftest import FakeDolos, record

COPY = "read parse solve print"
EDITED = "read parse solve emit"
OTHER = "graph queue visit count"


def _triples(pairs: tuple[PairScore, ...]) -> list[tuple[str, str, float]]:
    return [(pair.participant_low, pair.participant_high, pair.score) for pair in pairs]


async def test_each_pair_gets_its_best_score_and_the_attempts_behind_it(fake_dolos: FakeDolos) -> None:
    """Every attempt counts; the copy submitted before an edit is still found."""
    records = [
        record("a1", "alice", OTHER),
        record("a2", "alice", COPY),
        record("b1", "bob", COPY),
        record("b2", "bob", EDITED),
        record("c1", "carol", OTHER),
    ]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert _triples(result.pairs) == [("alice", "bob", 1.0), ("alice", "carol", 1.0), ("bob", "carol", 0.0)]
    alice_bob, alice_carol, bob_carol = result.pairs
    assert (alice_bob.submission_low, alice_bob.submission_high) == ("a2", "b1")
    assert (alice_carol.submission_low, alice_carol.submission_high) == ("a1", "c1")
    assert (bob_carol.submission_low, bob_carol.submission_high) == ("b1", "c1")


async def test_the_result_names_the_engine_that_produced_it(fake_dolos: FakeDolos) -> None:
    """Version, adapter version and fixed parameters travel with every result."""
    result = await analyze([], timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert result.engine.dolos_version == "2.9.3"
    assert result.engine.adapter_version == ENGINE_ADAPTER_VERSION
    assert result.engine.parameters == dict(DOLOS_PARAMETERS)
    assert result.pairs == ()


async def test_problems_are_never_compared_with_each_other(fake_dolos: FakeDolos) -> None:
    """The same code under two problems is not a pair."""
    records = [record("a1", "alice", COPY, problem="p1"), record("b1", "bob", COPY, problem="p2")]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert result.pairs == ()
    assert fake_dolos.calls() == []


async def test_groupers_are_never_compared_with_each_other(fake_dolos: FakeDolos) -> None:
    """Each grouper is analyzed alone, and its pairs carry its identifier."""
    records = [
        record("a1", "alice", COPY, grouper="g1"),
        record("b1", "bob", COPY, grouper="g1"),
        record("a2", "alice", COPY, grouper="g2"),
        record("c1", "carol", OTHER, grouper="g2"),
    ]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert [(pair.grouper_id, pair.participant_high, pair.score) for pair in result.pairs] == [
        ("g1", "bob", 1.0),
        ("g2", "carol", 0.0),
    ]
    assert [sorted(call["sources"].values()) for call in fake_dolos.calls()] == [[COPY, COPY], [OTHER, COPY]]


async def test_languages_are_analyzed_apart_then_reduced_together(fake_dolos: FakeDolos) -> None:
    """One Dolos run per common language; the pair keeps the better of them."""
    records = [
        record("a1", "alice", COPY),
        record("b1", "bob", EDITED),
        record("a2", "alice", COPY, language="java"),
        record("b2", "bob", COPY, language="java"),
    ]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    (pair,) = result.pairs
    assert (pair.score, pair.language_id, pair.submission_low, pair.submission_high) == (1.0, "java", "a2", "b2")
    languages = [call["argv"][call["argv"].index("--language") + 1] for call in fake_dolos.calls()]
    assert languages == ["java", "python"]


@pytest.mark.parametrize(
    ("language_id", "parser"),
    [("python3", "python"), ("gcc-c17", "c"), ("gcc-cpp23", "cpp"), ("c-sharp", "c-sharp"), ("java", "java")],
)
async def test_each_supported_language_selects_its_parser_explicitly(
    fake_dolos: FakeDolos, language_id: str, parser: str
) -> None:
    """Dolos is told the language; it is never left to detect one."""
    records = [record("a1", "alice", COPY, language=language_id), record("b1", "bob", COPY, language=language_id)]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    (call,) = fake_dolos.calls()
    assert call["argv"][call["argv"].index("--language") + 1] == parser
    assert result.pairs[0].language_id == language_id


async def test_no_common_language_is_no_pair_rather_than_zero(fake_dolos: FakeDolos) -> None:
    """Nothing was compared, so nothing is reported, and Dolos is not even run."""
    records = [record("a1", "alice", COPY), record("b1", "bob", COPY, language="java")]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert result.pairs == ()
    assert fake_dolos.calls() == []


async def test_a_real_zero_is_reported_as_a_pair(fake_dolos: FakeDolos) -> None:
    """Comparable sources with nothing in common score zero: a result, not an absence."""
    records = [record("a1", "alice", COPY), record("b1", "bob", OTHER)]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert _triples(result.pairs) == [("alice", "bob", 0.0)]
    assert result.uncomparable_submission_ids == ()


async def test_a_sparse_report_yields_the_same_zeros(fake_dolos: FakeDolos) -> None:
    """Whether Dolos lists zero pairs or omits them, the result is identical."""
    records = [record("a1", "alice", COPY), record("b1", "bob", OTHER), record("c1", "carol", COPY)]
    dense = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    fake_dolos.configure(sparse=True)
    sparse = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert sparse == dense
    assert _triples(sparse.pairs) == [("alice", "bob", 0.0), ("alice", "carol", 1.0), ("bob", "carol", 0.0)]


async def test_sources_without_fingerprints_are_listed_and_never_scored(fake_dolos: FakeDolos) -> None:
    """Empty and too-short sources are uncomparable: no zero is invented for them."""
    records = [
        record("a1", "alice", ""),
        record("b1", "bob", "x"),
        record("c1", "carol", COPY),
        record("d1", "dave", COPY),
    ]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert _triples(result.pairs) == [("carol", "dave", 1.0)]
    assert result.uncomparable_submission_ids == ("a1", "b1")


async def test_a_comparable_attempt_rescues_a_participant_with_an_empty_one(fake_dolos: FakeDolos) -> None:
    """Only the empty attempt is set aside; the participant's other attempt is compared."""
    records = [record("a1", "alice", ""), record("a2", "alice", COPY), record("b1", "bob", EDITED)]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    (pair,) = result.pairs
    assert (pair.score, pair.submission_low) == (pytest.approx(3 / 5), "a2")
    assert result.uncomparable_submission_ids == ("a1",)


async def test_unsupported_languages_are_set_aside_and_listed(fake_dolos: FakeDolos) -> None:
    """They reach no parser and are returned so a source can count them."""
    records = [
        record("a1", "alice", COPY),
        record("b1", "bob", COPY),
        record("a2", "alice", COPY, language="rust"),
        record("b2", "bob", COPY, language="rust"),
    ]

    result = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert result.unsupported_submission_ids == ("a2", "b2")
    assert len(fake_dolos.calls()) == 1
    assert _triples(result.pairs) == [("alice", "bob", 1.0)]


async def test_one_failing_run_fails_the_whole_analysis(fake_dolos: FakeDolos) -> None:
    """No partial result: the pairs already computed are not returned."""
    records = [
        record("a1", "alice", COPY, problem="p1"),
        record("b1", "bob", COPY, problem="p1"),
        record("a2", "alice", COPY, problem="p2"),
        record("b2", "bob", COPY, problem="p2"),
    ]
    fake_dolos.configure(metadata={"maxFingerprintPercentage": "0.9"})

    with pytest.raises(DolosOutputError):
        await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    fake_dolos.configure(exit=1)
    with pytest.raises(DolosProcessError):
        await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)


async def test_an_unvalidated_dolos_is_refused_before_any_source_is_written(fake_dolos: FakeDolos) -> None:
    """The version gate runs first."""
    fake_dolos.configure(version_output="Dolos v2.10.0")

    with pytest.raises(DolosUnavailableError):
        await analyze(
            [record("a1", "alice", COPY), record("b1", "bob", COPY)],
            timeout_seconds=30,
            dolos_executable=fake_dolos.executable,
        )

    assert fake_dolos.calls() == []


async def test_repeating_and_reordering_the_input_changes_nothing(fake_dolos: FakeDolos) -> None:
    """Same sources, any order, any number of times: same scores and witnesses."""
    randomizer = random.Random(302)
    vocabulary = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"]
    records = [
        record(f"{who}{attempt}", who, " ".join(randomizer.sample(vocabulary, 5)), problem=problem)
        for who in ("ann", "ben", "cy", "di")
        for problem in ("p1", "p2")
        for attempt in range(3)
    ]
    records = [
        SourceRecord(
            r.grouper_id,
            r.participant_id,
            r.problem_id,
            r.language_id,
            f"{r.problem_id}-{r.submission_id}",
            r.source_code,
        )
        for r in records
    ]
    expected = await analyze(records, timeout_seconds=30, dolos_executable=fake_dolos.executable)
    assert len(expected.pairs) == 12

    for _ in range(3):
        shuffled = records[:]
        randomizer.shuffle(shuffled)
        assert await analyze(shuffled, timeout_seconds=30, dolos_executable=fake_dolos.executable) == expected


async def test_adding_unrelated_participants_leaves_existing_pairs_untouched(fake_dolos: FakeDolos) -> None:
    """A pair's score and witnesses do not depend on who else was analyzed."""
    base = [record("a1", "alice", COPY), record("b1", "bob", EDITED)]
    before = await analyze(base, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    extra = [record(f"x{n}", f"extra{n}", OTHER) for n in range(5)]
    after = await analyze([*extra, *base], timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert before.pairs[0] in after.pairs
    assert len(after.pairs) == math.comb(7, 2)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param([record("s1", "alice", COPY), record("s1", "bob", COPY)], id="duplicate-submission"),
        pytest.param([record("", "alice", COPY)], id="empty-submission"),
        pytest.param([record("s1", "", COPY)], id="empty-participant"),
        pytest.param([record("s1", "alice", COPY, problem="")], id="empty-problem"),
        pytest.param([record("s1", "alice", COPY, grouper="")], id="empty-grouper"),
        pytest.param([SourceRecord("g", "alice", "p", "python3", 7, COPY)], id="non-string-id"),  # type: ignore[arg-type]
        pytest.param([SourceRecord("g", "alice", "p", "python3", "s1", b"x")], id="bytes-source"),  # type: ignore[arg-type]
    ],
)
async def test_input_that_breaks_the_contract_is_refused(fake_dolos: FakeDolos, bad: list[SourceRecord]) -> None:
    """Identifiers are non-empty strings and submissions are unique."""
    with pytest.raises(InvalidInputError):
        await analyze(bad, timeout_seconds=30, dolos_executable=fake_dolos.executable)

    assert fake_dolos.calls() == []


@pytest.mark.parametrize("timeout", [0, -1, math.inf, math.nan])
async def test_the_timeout_must_bound_the_run(fake_dolos: FakeDolos, timeout: float) -> None:
    """The caller owns the limit, and it has to be one."""
    with pytest.raises(InvalidInputError, match="timeout_seconds"):
        await analyze([], timeout_seconds=timeout, dolos_executable=fake_dolos.executable)


async def test_a_relative_dolos_path_serves_the_probe_and_every_run(
    fake_dolos: FakeDolos, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path is resolved once, so the runs start the file the probe validated."""
    monkeypatch.chdir(Path(fake_dolos.executable).parent)
    records = [record("a1", "alice", COPY), record("b1", "bob", COPY)]

    result = await analyze(records, timeout_seconds=30, dolos_executable="./dolos")

    assert _triples(result.pairs) == [("alice", "bob", 1.0)]
