#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Verify the guide's exact examples with production diff and reading functions."""

import pytest

from arena.services.similarity_help_examples import build_help_examples
from arena.services.similarity_report.pair_diff import build_pair_diff
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from shared.services.similarity_reading import (
    ComparisonState,
    PairScoreInput,
    Participant,
    Problem,
    RequestedParameters,
    ScaleState,
    index_by_pair,
    read_similarity,
)
from similarity.engine.reduction import is_better
from similarity.engine.types import PairScore


def test_displayed_source_examples_have_the_explained_text_differences() -> None:
    examples = build_help_examples()
    assert [example.key for example in examples.sources] == ["renamed", "literal", "whitespace"]
    assert [example.diff.replaced_lines for example in examples.sources] == [5, 1, 2]
    for example in examples.sources:
        assert example.diff == build_pair_diff(example.left, example.right)
        assert [line.text for line in example.diff.left_lines] == example.left.splitlines()
        assert [line.text for line in example.diff.right_lines] == example.right.splitlines()
        assert "Illustrative structural score" in example.explanation
    assert 'print("todos")' in examples.sources[1].diff.left_lines[2].text
    assert 'print("todas")' in examples.sources[1].diff.right_lines[2].text


def test_size_fallback_and_line_endings_keep_the_full_source() -> None:
    source = build_help_examples().sources[0].left
    endings = build_pair_diff(source, source.replace("\n", "\r\n"))
    assert endings.terminators_differ
    assert endings.replaced_lines == 0
    large = source + "é" * (MAX_DIFF_SOURCE_BYTES // 2)
    diff = build_pair_diff(large, source)
    assert diff.status == "too_large"
    assert [line.text for line in diff.left_lines] == large.splitlines()
    assert [line.text for line in diff.right_lines] == source.splitlines()


def test_displayed_chain_has_only_the_two_support_edges_and_preserves_absence_vs_zero() -> None:
    reading = build_help_examples().chain
    assert reading.parameters.minimum_problems == 2
    (group,) = reading.groups
    assert group.members == ("A", "B", "C")
    assert {(edge.participant_low, edge.participant_high, edge.count) for edge in group.edges} == {
        ("A", "B", 2),
        ("B", "C", 2),
    }
    counts = index_by_pair(reading.aggregate)
    assert counts[("A", "C")].count == 0
    assert counts[("A", "D")].count == 0
    assert counts[("B", "D")].count is None
    cells = index_by_pair(reading.problems[0].cells)
    assert cells[("A", "D")].state is ComparisonState.COMPARED
    assert cells[("A", "D")].score == 0
    assert cells[("B", "D")].state is ComparisonState.NO_COMPARISON
    assert cells[("B", "D")].score is None


def test_chain_graph_payload_matches_the_reading_and_carries_no_evidence() -> None:
    payload = build_help_examples().chain_graph()
    assert [item["user_id"] for item in payload["participants"]] == ["A", "B", "C", "D"]
    (group,) = payload["groups"]
    assert group["members"] == ["A", "B", "C"]
    assert {(edge["low"], edge["high"], edge["count"]) for edge in group["edges"]} == {("A", "B", 2), ("B", "C", 2)}
    assert all(edge["evidence"] == [] for edge in group["edges"])


def test_displayed_short_problem_has_high_median_and_relative_contrast() -> None:
    (problem,) = build_help_examples().short_problem.problems
    assert problem.median_score == 0.96
    cells = index_by_pair(problem.cells)
    assert cells[("A", "B")].intensity == 0
    assert cells[("A", "C")].intensity == 0
    assert cells[("B", "C")].intensity == pytest.approx(0.5)


@pytest.mark.parametrize(
    "selection,manual,expected", [((), None, None), (("p1",), 4, None), (None, None, 3), (None, 9, 5)]
)
def test_documented_selection_and_n_rules(
    selection: tuple[str, ...] | None, manual: int | None, expected: int | None
) -> None:
    reading = read_similarity(
        participants=[Participant("A"), Participant("B")],
        problems=[Problem(f"p{i}") for i in range(1, 6)],
        scores=[],
        requested=RequestedParameters(problems=selection, minimum_problems=manual),
    )
    assert reading.parameters.minimum_problems == expected
    assert reading.parameters.threshold == 0.9
    assert reading.parameters.minimum_problems_mode.value == ("manual" if manual else "auto")
    assert len(reading.problems) == 5  # Deselecting never removes per-problem access.
    assert not reading.groups


@pytest.mark.parametrize("score,median,state", [(1.0, 1.0, ScaleState.NO_CONTRAST), (None, None, ScaleState.NO_DATA)])
def test_documented_absent_median_and_median_one(score: float | None, median: float | None, state: ScaleState) -> None:
    reading = read_similarity(
        participants=[Participant("A"), Participant("B")],
        problems=[Problem("p")],
        scores=[] if score is None else [PairScoreInput("p", "A", "B", score, "a", "b")],
    )
    assert reading.problems[0].median_score == median
    assert reading.problems[0].scale_state is state
    assert reading.problems[0].cells[0].intensity == 0


def test_witness_tie_break_is_by_ids_instead_of_time_or_verdict() -> None:
    first = PairScore("set", "problem", "A", "B", 1.0, "a1", "b2", "python3")
    other = PairScore("set", "problem", "A", "B", 1.0, "a2", "b1", "python3")
    assert is_better(first, other)
    assert not is_better(other, first)
