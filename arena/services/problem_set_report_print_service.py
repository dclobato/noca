#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Printable snapshot of a teacher's problem set report, and its PDF.

Turns a :class:`TeacherProblemSetReport` into a plain-data renderer job for the
``problem_set_report`` template: the set's context, the four student progress
figures and the student matrix of the teacher's page, laid out for paper. The
follow-up groups stay on the screen. Like the problem PDF, the job is content
addressed, so asking again for an unchanged report reuses the cached file.

Nothing here decides who may see the report: the caller loads it through
:func:`build_teacher_problem_set_report`, which checks the class's teacher or an
admin, and serves the PDF only to that same viewer.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from arena.services.arena_problem_set_management_service import ReportStudentRow, TeacherProblemSetReport
from arena.version import APP_VERSION
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.valkey_service import ValkeyRuntime

#: The matrix prints upright up to this many problem columns; a wider set turns
#: the paper sideways.
PORTRAIT_MAX_PROBLEMS = 7

_ACCEPTED = "AC"


class ProblemSetReportPrintError(RuntimeError):
    """Raised when a problem set report PDF cannot be produced."""


def report_orientation(problem_count: int) -> str:
    """Return the paper orientation for a matrix of ``problem_count`` problem columns.

    Args:
        problem_count: Number of problems in the set.

    Returns:
        ``"portrait"`` up to :data:`PORTRAIT_MAX_PROBLEMS` problems, else ``"landscape"``.
    """
    return "portrait" if problem_count <= PORTRAIT_MAX_PROBLEMS else "landscape"


def _rate(count: int, total: int) -> str:
    """Format ``count`` of ``total`` like the report page does (one decimal)."""
    return f"{(count / total * 100) if total else 0:.1f}%"


def _student_row(row: ReportStudentRow, problem_count: int) -> dict[str, Any]:
    accepted = sum(1 for verdict in row.verdicts if verdict == _ACCEPTED)
    submitted = sum(1 for verdict in row.verdicts if verdict is not None)
    return {
        "name": row.user_name,
        "snapshot": row.snapshot_rating,
        "ac_rate": _rate(accepted, problem_count),
        "sub_rate": _rate(submitted, problem_count),
        "verdicts": list(row.verdicts),
    }


def build_report_print_spec(
    report: TeacherProblemSetReport,
    *,
    class_name: str,
    brand_name: str,
    format_time: Callable[[datetime], str],
) -> RenderJobSpec:
    """Snapshot a problem set report as a renderer job.

    Args:
        report: The report, already loaded for an authorized viewer.
        class_name: Name of the class the problem set belongs to.
        brand_name: Arena's configured public brand name.
        format_time: Formats the set's start and deadline for the viewer. Its
            output is part of the job, so viewers in different time zones get
            different PDFs.

    Returns:
        A ``problem_set_report`` job, footed with the platform credit and, past
        one page, page numbers.
    """
    problem_count = len(report.problems)
    student_count = len(report.students)
    complete = (
        sum(1 for row in report.students if all(verdict == _ACCEPTED for verdict in row.verdicts))
        if problem_count
        else 0
    )
    data: dict[str, Any] = {
        "set": report.name,
        "class": class_name,
        "description": report.description or None,
        "starts": format_time(report.starts_on) if report.starts_on else None,
        "due": format_time(report.deadline) if report.deadline else None,
        "orientation": report_orientation(problem_count),
        "snapshot": report.snapshot_available,
        "summary": {
            "students": student_count,
            "no_submissions": report.no_submission_student_count,
            "no_ac": report.no_ac_student_count,
            "submitted_no_ac": report.no_ac_student_count - report.no_submission_student_count,
            "with_ac": student_count - report.no_ac_student_count,
            "complete": complete,
        },
        "problems": [problem.arena_number for problem in report.problems],
        "students": [_student_row(row, problem_count) for row in report.students],
        "accepted": [
            sum(1 for row in report.students if row.verdicts[index] == _ACCEPTED) for index in range(problem_count)
        ],
    }
    return RenderJobSpec(
        RenderTemplate.PROBLEM_SET_REPORT,
        data=data,
        fields={"title": f"{brand_name} - {report.name} - {class_name}"},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )


async def ensure_report_pdf(
    runtime: ValkeyRuntime, spool: RenderSpool, spec: RenderJobSpec, *, ttl_seconds: int
) -> Path:
    """Return a cached PDF or enqueue and await one bounded renderer attempt.

    Args:
        runtime: The Arena application's Valkey runtime.
        spool: Filesystem shared with the renderer.
        spec: The normalized print job.
        ttl_seconds: Queue deadline; the HTTP wait is separately capped at 30 seconds.

    Returns:
        The immutable, integrity-checked cached PDF path.

    Raises:
        ProblemSetReportPrintError: On absent/unknown renderers, a queue outage, rendering failure, or timeout.
    """
    try:
        return await ensure_render_pdf(runtime, spool, spec, ttl_seconds=ttl_seconds, label="problem set report PDF")
    except RenderPdfError as exc:
        raise ProblemSetReportPrintError(str(exc)) from exc
