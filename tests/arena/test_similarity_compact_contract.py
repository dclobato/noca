#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Compact transport preserves the shared reading and displayed boundaries."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from arena.services.similarity_report import serialization
from arena.services.similarity_report.models import FrozenProblemRow, ReportScope, ReportState, SimilarityReport
from shared.services.similarity_reading import (
    ComparisonState,
    Participant,
    Problem,
    RequestedParameters,
    read_similarity,
)
from shared.services.similarity_reading.types import ProblemCell
from tests.shared._similarity_reading_builders import score

TEMPLATE = "/classes/c/problem-sets/s/similarity/problems/{problem}/pairs/{low}/{high}?threshold=0.9&n=2"


def _report() -> SimilarityReport:
    """Build a display order opposite to UUID order, with a historical problem."""
    scope = ReportScope(
        "s",
        "c",
        "Set",
        ReportState.AVAILABLE,
        (
            FrozenProblemRow("gone", None, 1, "Purged"),
            FrozenProblemRow("p2", "p2", 2, "Two"),
            FrozenProblemRow("p1", "p1", 3, "One"),
        ),
        None,
    )
    reading = read_similarity(
        participants=[Participant("z", "Ana"), Participant("a", "Bia"), Participant("silent", "Caio")],
        problems=[Problem(row.reading_id, str(row.arena_number), row.available) for row in scope.composition],
        scores=[score("p1", "a", "z", 1.0), score("p2", "a", "z", 0.0)],
    )
    return SimilarityReport(scope, reading, {"z": "Ana", "a": "Bia", "silent": "Caio"})


def test_indices_follow_display_and_scope_order_and_keep_compared_zero() -> None:
    """Canonical low/high are independent of display order; missing is not zero."""
    report = _report()
    payload = serialization.serialize_report(report, TEMPLATE)
    reading = payload["reading"]
    assert [person["user_id"] for person in reading["participants"]] == ["z", "a", "silent"]
    assert reading["pair_url_template"] == TEMPLATE
    assert reading["aggregate"] == [[1, 0, 1, 2, [2]]]
    problems = {item["problem_id"]: item for item in reading["problem_readings"]}
    assert problems["p2"]["cells"] == [[1, 0, 0.0, 0.0]]
    assert problems["gone"]["cells"] == []
    assert len(problems["p1"]["cells"]) == 1
    assert report.reading is not None and len(report.reading.problems[1].cells) == 3


@pytest.mark.parametrize(
    ("score_value", "intensity", "expected"),
    [
        (0.8849557522123894, 0.20000001, {"score": 0.8849557522123894, "bucket": 2}),
        (0.124999999, 0.00000001, {"score": 0.124999999, "bucket": 1}),
        (0.125, 0.0, None),
        (0.0, 1.0, None),
    ],
)
def test_sparse_overrides_preserve_js_rounding_and_colour(
    score_value: float, intensity: float, expected: dict[str, float | int] | None
) -> None:
    """Exact ties remain JS-formatted, and rounding cannot erase a positive tint."""
    cell = ProblemCell("a", "z", ComparisonState.COMPARED, score_value, intensity, "secret-a", "secret-z")
    row = serialization._serialize_cell(cell, {"a": 1, "z": 0})
    assert row[:4] == [1, 0, round(score_value, 4), round(intensity, 4)]
    assert (row[4] if len(row) > 4 else None) == expected


def test_single_problem_serializes_only_requested_matrix() -> None:
    """The targeted serializer never packs aggregate, groups, or other cells."""
    report = _report()
    full = serialization.serialize_report(report, TEMPLATE)
    with patch.object(serialization, "_serialize_problem", wraps=serialization._serialize_problem) as pack:
        single = serialization.serialize_problem_report(report, "p1", TEMPLATE)
    assert single is not None
    assert pack.call_count == 1 and pack.call_args.args[0].problem_id == "p1"
    assert single["reading"] == full["reading"]["problem_readings"][2]
    assert single["participants"] == full["reading"]["participants"]
    assert single["pair_url_template"] == TEMPLATE
    assert "aggregate" not in single and "groups" not in single
    assert serialization.serialize_problem_report(report, "gone", TEMPLATE) is None
    assert serialization.serialize_problem_report(report, "unknown", TEMPLATE) is None


def test_no_reading_and_empty_selection_keep_their_meaning() -> None:
    """Unavailable reports have no reading; an empty selection keeps matrices."""
    report = _report()
    unavailable = replace(report, reading=None)
    assert serialization.serialize_report(unavailable, TEMPLATE)["reading"] is None
    assert serialization.serialize_problem_report(unavailable, "p1", TEMPLATE) is None
    assert report.reading is not None
    reading = read_similarity(
        participants=[Participant("a", "Ana"), Participant("z", "Bia")],
        problems=[Problem("p1", "1"), Problem("p2", "2")],
        scores=[score("p1", "a", "z", 1.0)],
        requested=RequestedParameters(problems=[]),
    )
    packed = serialization.serialize_report(replace(report, reading=reading), TEMPLATE)["reading"]
    assert packed["parameters"]["problems"] == []
    assert packed["aggregate"] == [] and packed["groups"] == []
    assert packed["problem_readings"][0]["cells"]


def test_modest_class_transport_stays_below_the_payload_budget() -> None:
    """A full 37-student, five-problem matrix must not repeat UUIDs or URLs."""
    from itertools import combinations
    from uuid import UUID

    from fastapi.responses import JSONResponse

    participants = [Participant(str(UUID(int=i + 1)), f"Student {i:02}") for i in range(37)]
    problems = [Problem(str(UUID(int=100 + i)), str(i)) for i in range(5)]
    reading = read_similarity(
        participants=participants,
        problems=problems,
        scores=[
            score(problem.problem_id, low.participant_id, high.participant_id, 0.5777777777777777)
            for problem in problems
            for low, high in combinations(participants, 2)
        ],
    )
    scope = ReportScope(
        "s",
        "c",
        "Set",
        ReportState.AVAILABLE,
        tuple(FrozenProblemRow(p.problem_id, p.problem_id, i + 1, f"Problem {i}") for i, p in enumerate(problems)),
        None,
    )
    report = SimilarityReport(scope, reading, {p.participant_id: p.sort_key for p in participants})
    body = JSONResponse(serialization.serialize_report(report, TEMPLATE)).body
    assert len(body) < 100_000
    assert body.count(TEMPLATE.encode()) == 1
