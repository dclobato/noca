#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""JSON contract of the similarity report.

The serialized report is what the interface renders. It carries scores, states,
display names and problem metadata, and pair links; it never carries source
code, syntax trees or submission identifiers. Reaching evidence takes a pair URL,
which is authorized again where it lands. Display names and titles are plain
strings for the client to insert as text, never as HTML.
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from math import ceil
from typing import Any

from arena.services.similarity_report.models import ReportScope, SimilarityReport
from arena.services.similarity_report.parameters import reading_query_params
from shared.services.similarity_reading import ComparisonState, SimilarityReading
from shared.services.similarity_reading.types import ProblemCell, ProblemReading


def serialize_scope(scope: ReportScope) -> dict[str, Any]:
    """Serialize availability and analysis metadata.

    Args:
        scope: The authorized scope.

    Returns:
        State, composition and the analysis facts. The unsupported count is
        labelled as referring to the analysed set: it is not filtered by
        enrolment.
    """
    analysis = scope.analysis
    return {
        "set_id": scope.set_id,
        "name": scope.set_name,
        "state": scope.state.value,
        "problems": [
            {
                "problem_id": row.reading_id,
                "available": row.available,
                "arena_number": row.arena_number,
                "title": row.title,
            }
            for row in scope.composition
        ],
        "analysis": None
        if analysis is None
        else {
            "status": analysis.status,
            "finished_at": analysis.finished_at.isoformat(),
            "engine_version": analysis.dolos_version,
            "analyzed_set": {
                "submissions": analysis.analyzed_submission_count,
                "ignored_unsupported_language": analysis.unsupported_submission_count,
                "scope": "analysed set; not filtered by current enrolment",
                "unsupported_languages": [
                    {"language_id": item.language_id, "name": item.name, "submissions": item.submissions}
                    for item in analysis.unsupported_languages
                ],
            },
            "failure_code": analysis.failure_code,
        },
    }


def _earlier(low: str, high: str, times: dict[str, datetime]) -> str:
    """Say which side of an edge was registered first, by ``created_at`` only.

    Returns ``low``, ``high`` or ``simultaneous`` (equal timestamps, or a time
    that is not known). It is auxiliary evidence of registration order, never a
    statement about who copied from whom, and is never inferred from an id.
    """
    first, second = times.get(low), times.get(high)
    if first is None or second is None or first == second:
        return "simultaneous"
    return "low" if first < second else "high"


def _serialize_cell(cell: ProblemCell, indices: dict[str, int]) -> list[Any]:
    """Pack a compared cell, preserving the old JS text and colour at boundaries."""
    assert cell.score is not None
    score, intensity = round(cell.score, 4), round(cell.intensity, 4)
    row: list[Any] = [indices[cell.participant_low], indices[cell.participant_high], score, intensity]
    # JS toFixed chooses the larger integer on a tie, unlike Python's format.
    # Compare exact binary floats so double rounding cannot change visible text.
    quantum = Decimal("0.01")
    original_text = Decimal.from_float(cell.score).quantize(quantum, rounding=ROUND_HALF_UP)
    rounded_text = Decimal.from_float(score).quantize(quantum, rounding=ROUND_HALF_UP)
    overrides: dict[str, float | int] = {}
    if original_text != rounded_text:
        overrides["score"] = cell.score
    original_bucket = ceil(min(max(cell.intensity, 0), 1) * 5)
    if original_bucket != ceil(min(max(intensity, 0), 1) * 5):
        overrides["bucket"] = original_bucket
    if overrides:
        row.append(overrides)
    return row


def _serialize_problem(problem: ProblemReading, indices: dict[str, int]) -> dict[str, Any]:
    """Pack one matrix using the reading's participant display indices."""
    return {
        "problem_id": problem.problem_id,
        "available": problem.available,
        "selected": problem.selected,
        "median_score": problem.median_score,
        "typical_size_bytes": problem.typical_size_bytes,
        "scale_state": problem.scale_state.value,
        "cells": [_serialize_cell(cell, indices) for cell in problem.cells if cell.state is ComparisonState.COMPARED],
    }


def _parameters(reading: SimilarityReading) -> dict[str, Any]:
    """Serialize effective parameters without changing their precision or meaning."""
    parameters = reading.parameters
    return {
        "problems": list(parameters.selected_problems),
        "threshold": parameters.threshold,
        "n_mode": parameters.minimum_problems_mode.value,
        "n_requested": parameters.minimum_problems_requested,
        "n": parameters.minimum_problems,
        "groups_applicable": parameters.groups_applicable,
        "query": dict(reading_query_params(parameters)),
    }


def _participants(reading: SimilarityReading, names: dict[str, str]) -> list[dict[str, str]]:
    """Return the index table in the server's participant display order."""
    return [{"user_id": user_id, "name": names.get(user_id, "")} for user_id in reading.participants]


def _serialize_reading(
    reading: SimilarityReading,
    names: dict[str, str],
    pair_url_template: str,
    times: dict[str, datetime],
    problem_indices: dict[str, int],
) -> dict[str, Any]:
    indices = {user_id: index for index, user_id in enumerate(reading.participants)}
    return {
        "pair_url_template": pair_url_template,
        "parameters": _parameters(reading),
        "participants": _participants(reading, names),
        "aggregate": [
            [
                indices[pair.participant_low],
                indices[pair.participant_high],
                pair.count,
                pair.compared_problems,
                [problem_indices[problem_id] for problem_id in pair.matched_problems],
            ]
            for pair in reading.aggregate
            if pair.state is ComparisonState.COMPARED
        ],
        "groups": [
            {
                "members": list(group.members),
                "edges": [
                    {
                        "low": edge.participant_low,
                        "high": edge.participant_high,
                        "count": edge.count,
                        "evidence": [
                            {
                                "problem_id": item.problem_id,
                                "score": item.score,
                                "earlier": _earlier(item.submission_low, item.submission_high, times),
                            }
                            for item in edge.evidence
                        ],
                    }
                    for edge in group.edges
                ],
            }
            for group in reading.groups
        ],
        "problem_readings": [_serialize_problem(problem, indices) for problem in reading.problems],
    }


def serialize_report(report: SimilarityReport, pair_url_template: str) -> dict[str, Any]:
    """Serialize a report for the JSON contract.

    Args:
        report: The report for one request.
        pair_url_template: Server URL with ``{problem}``, ``{low}``, and ``{high}`` placeholders.

    Returns:
        A JSON-ready mapping. ``reading`` is ``None`` unless the report is
        available.
    """
    payload = serialize_scope(report.scope)
    payload["reading"] = (
        None
        if report.reading is None
        else _serialize_reading(
            report.reading,
            report.names,
            pair_url_template,
            report.submission_times,
            {item["problem_id"]: index for index, item in enumerate(payload["problems"])},
        )
    )
    return payload


def serialize_problem_report(
    report: SimilarityReport, problem_id: str, pair_url_template: str
) -> dict[str, Any] | None:
    """Serialize only one available matrix, or return None for an absent problem.

    Args:
        report: Authorized report with the same roster used by the full report.
        problem_id: Requested live problem, whether selected or not.
        pair_url_template: Server-owned pair route and canonical query.

    Returns:
        The single-problem contract, or None when no matrix is available.
    """
    reading = report.reading
    if reading is None:
        return None
    problem = next((item for item in reading.problems if item.problem_id == problem_id and item.available), None)
    if problem is None:
        return None
    scope = serialize_scope(report.scope)
    indices = {user_id: index for index, user_id in enumerate(reading.participants)}
    return {
        "set_id": scope["set_id"],
        "state": scope["state"],
        "analysis": scope["analysis"],
        "parameters": _parameters(reading),
        "participants": _participants(reading, report.names),
        "pair_url_template": pair_url_template,
        "problem": next(item for item in scope["problems"] if item["problem_id"] == problem_id),
        "reading": _serialize_problem(problem, indices),
    }
