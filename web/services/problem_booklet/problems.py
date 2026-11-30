#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Booklet parts for a contest's problems, in label order.

Each problem prints the way its contestant print view does
(``contest/problem_print.html``): header, figure, statement, resource limits
when the contest shows them, and the public samples -- test cases, or sample
interactions for an interactive problem. Statements and explanations are
printed as authored; only the surrounding labels are English.

A Markdown statement is one render job. An uploaded PDF statement is inserted
as it is (scaled to A4 when merged), followed by a render job holding the rest
of the problem, which therefore starts on a new page.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.enumerations import ProblemValidatorType
from shared.services.public_sample_text import load_locked_public_samples
from shared.services.render_problem_image import render_problem_image
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from shared.services.scoreboard_projection import ordinal_to_label
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem
from web.services.problem_booklet.parts import BookletPart
from web.services.problem_service.language_limits import effective_limits_for_language


def _limits(problem: Problem, contest: Contest, languages: list[Language]) -> list[dict[str, Any]]:
    """Return the effective per-language limits, or nothing when the contest hides them."""
    if not contest.show_limits:
        return []
    overrides = {limit.language_id: limit for limit in problem.language_limits}
    rows = []
    for language in languages:
        limits = effective_limits_for_language(problem, overrides.get(language.id))
        rows.append(
            {
                "language": language.name,
                "time_limit_ms": limits.time_limit_ms,
                "memory_limit_kb": limits.memory_limit_kb,
                "pids_limit": limits.pids_limit,
                "output_limit_in_bytes": limits.output_limit_in_bytes,
            }
        )
    return rows


def _interactions(problem: Problem) -> list[dict[str, Any]]:
    visible = sorted(
        (interaction for interaction in problem.sample_interactions if interaction.hidden_at is None),
        key=lambda interaction: (interaction.ordinal, interaction.id),
    )
    return [
        {"ordinal": item.ordinal, "transcript": item.transcript, "explanation": item.explanation} for item in visible
    ]


async def _problem_parts(
    session: AsyncSession,
    problem: Problem,
    contest: Contest,
    languages: list[Language],
    *,
    statement_dir: Path,
    testcase_dir: Path,
) -> list[BookletPart]:
    label = ordinal_to_label(problem.ordinal)
    locked = await load_locked_public_samples(
        session,
        domain="contest",
        problem_id=problem.id,
        testcase_dir=testcase_dir,
        statement_dir=statement_dir,
    )
    interactive = locked.validator_type is ProblemValidatorType.INTERACTIVE
    samples = [
        {"input": in_text, "output": out_text, "explanation": explanation}
        for _, in_text, out_text, explanation in locked.samples
    ]
    figure, images = render_problem_image(
        problem.problem_image_base64, problem.problem_image_mime, problem.problem_image_caption
    )
    data: dict[str, Any] = {
        "label": label,
        "title": problem.title,
        "author": problem.author,
        "color": problem.color,
        "image": figure,
        "statement": "none",
        "limits": _limits(problem, contest, languages),
        "interactive": interactive,
        "samples": [] if interactive else samples,
        "interactions": _interactions(problem) if interactive else [],
    }
    markdown = ""
    parts: list[BookletPart] = []
    if locked.statement_kind == "md":
        data["statement"] = "markdown"
        markdown = locked.statement_md
    elif locked.statement_kind == "pdf" and locked.statement_pdf_path is not None:
        data["statement"] = "pdf"
        parts.append(BookletPart(f"Problem {label} statement (PDF)", pdf_path=locked.statement_pdf_path))
    spec = RenderJobSpec(RenderTemplate.PROBLEM, markdown=markdown, data=data, images=images)
    suffix = " samples" if data["statement"] == "pdf" else ""
    parts.append(BookletPart(f"Problem {label}{suffix}", spec=spec))
    return parts


async def problem_parts(
    session: AsyncSession,
    contest: Contest,
    languages: list[Language],
    *,
    statement_dir: Path,
    testcase_dir: Path,
) -> list[BookletPart]:
    """Return every problem's booklet parts, in label order.

    Args:
        session: Database session.
        contest: The contest.
        languages: The contest's allowed languages, in display order.
        statement_dir: ``NOCA_WEB_PROBLEM_STATEMENT_DIR``.
        testcase_dir: ``NOCA_PROBLEM_TESTCASE_DIR``.

    Returns:
        The parts of every problem, one after the other.
    """
    # Only what the booklet prints: the status partial recomputes the parts on
    # every poll, so the profiling history the general loader brings is too heavy.
    result = await session.execute(
        select(Problem)
        .where(Problem.contest_id == contest.id)
        .options(
            selectinload(Problem.test_cases),
            selectinload(Problem.sample_interactions),
            selectinload(Problem.language_limits),
        )
        .order_by(Problem.ordinal, Problem.id)
    )
    parts: list[BookletPart] = []
    for problem in result.scalars().all():
        parts += await _problem_parts(
            session, problem, contest, languages, statement_dir=statement_dir, testcase_dir=testcase_dir
        )
    return parts
