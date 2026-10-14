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

from collections.abc import Callable
from datetime import datetime
from typing import Any

from arena.services.similarity_report.models import ReportScope, SimilarityReport
from arena.services.similarity_report.parameters import reading_query_params
from shared.services.similarity_reading import ComparisonState, SimilarityReading

PairUrl = Callable[[str, str, str], str]
"""Build the pair URL from ``(problem_id, user_low, user_high)``."""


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


def _serialize_reading(
    reading: SimilarityReading, names: dict[str, str], pair_url: PairUrl, times: dict[str, datetime]
) -> dict[str, Any]:
    parameters = reading.parameters
    problems = []
    for problem in reading.problems:
        cells = [
            {
                "low": cell.participant_low,
                "high": cell.participant_high,
                "state": cell.state.value,
                "score": cell.score,
                "intensity": cell.intensity,
                "url": pair_url(problem.problem_id, cell.participant_low, cell.participant_high)
                if cell.state is ComparisonState.COMPARED
                else None,
            }
            for cell in problem.cells
        ]
        problems.append(
            {
                "problem_id": problem.problem_id,
                "available": problem.available,
                "selected": problem.selected,
                "median_score": problem.median_score,
                "typical_size_bytes": problem.typical_size_bytes,
                "scale_state": problem.scale_state.value,
                "cells": cells,
            }
        )
    return {
        "parameters": {
            "problems": list(parameters.selected_problems),
            "threshold": parameters.threshold,
            "n_mode": parameters.minimum_problems_mode.value,
            "n_requested": parameters.minimum_problems_requested,
            "n": parameters.minimum_problems,
            "groups_applicable": parameters.groups_applicable,
            "query": dict(reading_query_params(parameters)),
        },
        "participants": [{"user_id": user_id, "name": names.get(user_id, "")} for user_id in reading.participants],
        "aggregate": [
            {
                "low": pair.participant_low,
                "high": pair.participant_high,
                "state": pair.state.value,
                "count": pair.count,
                "compared_problems": pair.compared_problems,
                "matched_problems": list(pair.matched_problems),
            }
            for pair in reading.aggregate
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
                                "url": pair_url(item.problem_id, edge.participant_low, edge.participant_high),
                            }
                            for item in edge.evidence
                        ],
                    }
                    for edge in group.edges
                ],
            }
            for group in reading.groups
        ],
        "problem_readings": problems,
    }


def serialize_report(report: SimilarityReport, pair_url: PairUrl) -> dict[str, Any]:
    """Serialize a report for the JSON contract.

    Args:
        report: The report for one request.
        pair_url: Builds the pair URL of a compared cell or support edge.

    Returns:
        A JSON-ready mapping. ``reading`` is ``None`` unless the report is
        available.
    """
    payload = serialize_scope(report.scope)
    payload["reading"] = (
        None
        if report.reading is None
        else _serialize_reading(report.reading, report.names, pair_url, report.submission_times)
    )
    return payload
