#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Printable snapshot of one student's solution evolution, and its PDF.

Turns a :class:`SubmissionEvolution` into a plain-data renderer job for the
``submission_evolution`` template: the same attempts, sources and line marks as
the teacher's page, laid out for paper. Like the problem PDF, the job is content
addressed, so asking again for an unchanged evolution reuses the cached file.

Unlike a problem, the content is a student's work. Nothing here decides who may
see it: the caller loads the evolution through
:func:`get_student_problem_evolution`, which checks the class's teacher or an
admin, and serves the PDF only to that same viewer.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from arena.services.arena_submission_evolution_service import EvolutionAttempt, SubmissionEvolution
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from arena.version import APP_VERSION
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.valkey_service import ValkeyRuntime


class EvolutionPrintError(RuntimeError):
    """Raised when a solution evolution PDF cannot be produced."""


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _attempt_notes(attempt: EvolutionAttempt) -> list[str]:
    """Return the sentences describing how an attempt relates to the one before it.

    Mirrors the notes of ``classes/problem_set_student_evolution.html``.
    """
    notes: list[str] = []
    diff = attempt.diff
    if attempt.previous_language_name:
        note = (
            f"Language changed from {attempt.previous_language_name} (attempt {attempt.number - 1}) "
            f"to {attempt.language_name}."
        )
        if diff and diff.compared:
            note += " The comparison below is textual only."
        notes.append(note)
    if not attempt.evaluated:
        notes.append("This attempt has no completed evaluation, so it is shown without a comparison.")
    elif diff is None or attempt.compared_to is None:
        if attempt.number == 1:
            notes.append("Initial version: there is no earlier attempt to compare with.")
        else:
            notes.append("First evaluated attempt: there is no earlier evaluated attempt to compare with.")
    else:
        previous = attempt.compared_to.number
        if diff.status == "too_large":
            notes.append(
                f"No comparison with attempt {previous}: one of the two source codes is larger than "
                f"{MAX_DIFF_SOURCE_BYTES // 1024} KiB. The full code is shown below."
            )
        elif diff.status == "too_repetitive":
            notes.append(
                f"No comparison with attempt {previous}: the two source codes repeat the same lines too often "
                "to be compared reliably. The full code is shown below."
            )
        elif diff.status == "unchanged":
            notes.append(f"No changes in the code since attempt {previous}.")
        elif diff.status == "unchanged_line_endings":
            notes.append(f"No changes since attempt {previous} after normalizing line endings.")
        else:
            notes.append(
                f"Compared with attempt {previous}: {_plural(diff.added_lines, 'line')} added or changed, "
                f"{_plural(diff.removed_lines, 'line')} removed."
            )
        if diff.final_newline:
            notes.append(f"The line break at the end of the file was {diff.final_newline} since attempt {previous}.")
    return notes


def _attempt_rows(attempt: EvolutionAttempt) -> list[dict[str, Any]]:
    """Flatten an attempt's blocks into printable rows.

    Each row has a ``kind`` (``same``, ``added``, ``removed`` or ``label``), the
    current line ``number`` (``None`` for lines of the previous attempt) and its
    ``text``.
    """
    rows: list[dict[str, Any]] = []
    for block in attempt.blocks:
        if block.removed and attempt.compared_to is not None:
            first, last = block.lines[0].number, block.lines[-1].number
            span = f"its line {first}" if first == last else f"its lines {first}–{last}"
            rows.append(
                {"kind": "label", "number": None, "text": f"Removed from attempt {attempt.compared_to.number} ({span})"}
            )
        for line in block.lines:
            if block.removed:
                rows.append({"kind": "removed", "number": None, "text": line.text})
            else:
                rows.append({"kind": "added" if line.added else "same", "number": line.number, "text": line.text})
    return rows


def _feedback_state(attempt: EvolutionAttempt) -> str | None:
    """Return ``given``/``none`` for an attempt feedback applies to, else ``None``."""
    if not attempt.verdict or attempt.verdict == "AC":
        return None
    return "given" if attempt.has_feedback else "none"


def build_evolution_print_spec(
    evolution: SubmissionEvolution,
    *,
    student_name: str,
    class_name: str,
    brand_name: str,
    format_time: Callable[[datetime], str],
) -> RenderJobSpec:
    """Snapshot a solution evolution as a renderer job.

    Args:
        evolution: The attempts, already loaded for an authorized viewer.
        student_name: Display name of the student.
        class_name: Name of the class the problem set belongs to.
        brand_name: Arena's configured public brand name.
        format_time: Formats a submission time for the viewer. Its output is part
            of the job, so viewers in different time zones get different PDFs.

    Returns:
        A ``submission_evolution`` job, footed with the platform credit and, past
        one page, page numbers.
    """
    heading = f"Problem #{evolution.arena_number}: {evolution.problem_title}"
    attempts = [
        {
            "number": attempt.number,
            "submitted": format_time(attempt.submitted_at),
            "language": attempt.language_name,
            "verdict": attempt.verdict,
            "evaluated": attempt.evaluated,
            "feedback": _feedback_state(attempt),
            "notes": _attempt_notes(attempt),
            "rows": _attempt_rows(attempt),
        }
        for attempt in evolution.attempts
    ]
    data: dict[str, Any] = {
        "heading": heading,
        "student": student_name,
        "problem_set": evolution.problem_set_name,
        "class": class_name,
        "attempts": attempts,
    }
    return RenderJobSpec(
        RenderTemplate.SUBMISSION_EVOLUTION,
        data=data,
        fields={"title": f"{brand_name} - {student_name} - {heading}"},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )


async def ensure_evolution_pdf(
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
        EvolutionPrintError: On absent/unknown renderers, a queue outage, rendering failure, or timeout.
    """
    try:
        return await ensure_render_pdf(runtime, spool, spec, ttl_seconds=ttl_seconds, label="solution evolution PDF")
    except RenderPdfError as exc:
        raise EvolutionPrintError(str(exc)) from exc
