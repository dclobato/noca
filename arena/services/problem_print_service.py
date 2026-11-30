#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Produce Arena problem PDFs through the isolated renderer worker."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.services.admin_problem_interaction_service import list_interactions
from arena.services.problem_browse_service import AuthorInfo
from arena.version import APP_VERSION
from shared.enumerations import ProblemValidatorType
from shared.services.locked_testcase_reads import Recheck, TestCaseReadUnavailable
from shared.services.public_sample_text import load_locked_public_samples
from shared.services.render_pdf import RenderPdfError, ensure_render_pdf
from shared.services.render_problem_image import render_problem_image
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.valkey_service import ValkeyRuntime


class ProblemPrintError(RuntimeError):
    """Raised when a problem PDF cannot be produced."""


def _utc_timestamp(value: datetime) -> str:
    """Format ``value`` in UTC.

    Printed PDFs are cached by content, so nothing viewer-specific such as a
    local timezone may reach them: one problem version is one PDF for everyone.
    """
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


async def build_problem_print_spec(
    session: AsyncSession,
    problem: ArenaProblem,
    author: AuthorInfo,
    *,
    brand_name: str,
    testcase_dir: Path,
    recheck: Recheck | None = None,
) -> RenderJobSpec:
    """Snapshot printable content without private test cases or hidden authors.

    Args:
        session: Database session for visible sample interactions.
        problem: Accessible problem with categories, collection, and test cases loaded.
        author: Public attribution resolved by the problem browse service.
        brand_name: Arena's configured public brand name.
        testcase_dir: Arena's test-case directory.

    Returns:
        A normalized job using the booklet's problem template, footed with the
        platform credit and, past one page, page numbers.
    """
    figure, images = render_problem_image(
        problem.problem_image_base64, problem.problem_image_mime, problem.problem_image_caption
    )
    metadata = []
    if not problem.hide_author_show_source and author.affiliation_name:
        metadata.append({"label": "Affiliation", "value": author.affiliation_name})
    if problem.source:
        metadata.append({"label": "Source", "value": problem.source})
    metadata.append({"label": "Last updated at", "value": _utc_timestamp(problem.updated_at)})
    if problem.collection:
        metadata.append({"label": "Collection", "value": problem.collection.name})
    if problem.categories:
        metadata.append({"label": "Categories", "value": ", ".join(sorted(c.name for c in problem.categories))})

    try:
        locked = await load_locked_public_samples(
            session,
            domain="arena",
            problem_id=problem.id,
            testcase_dir=testcase_dir,
            recheck=recheck,
        )
    except TestCaseReadUnavailable as exc:
        raise ProblemPrintError(
            "The problem's test data is temporarily unavailable. Try again in a few seconds."
        ) from exc

    interactive = locked.validator_type is ProblemValidatorType.INTERACTIVE
    samples = []
    interactions = []
    if interactive:
        interactions = [
            {"ordinal": item.ordinal, "transcript": item.transcript, "explanation": item.explanation}
            for item in await list_interactions(session, problem.id)
        ]
    else:
        samples = [
            {"input": input_text, "output": output_text, "explanation": explanation}
            for _, input_text, output_text, explanation in locked.samples
        ]

    title = f"Problem #{problem.arena_number}: {problem.title}"
    data: dict[str, Any] = {
        "heading": title,
        "title": problem.title,
        "author": None if problem.hide_author_show_source else (author.name or "—"),
        "metadata": metadata,
        "image": figure,
        "statement": "markdown",
        "limits": [
            {
                "time_limit_ms": problem.time_limit_ms,
                "memory_limit_kb": problem.memory_limit_kb,
                "pids_limit": problem.pids_limit,
                "output_limit_in_bytes": problem.output_limit_in_bytes,
            }
        ],
        "interactive": interactive,
        "samples": samples,
        "interactions": interactions,
    }
    return RenderJobSpec(
        RenderTemplate.PROBLEM,
        markdown=problem.problem_statement,
        data=data,
        images=images,
        fields={"title": f"{brand_name} - {title}"},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )


async def ensure_problem_pdf(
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
        ProblemPrintError: On absent/unknown renderers, a queue outage, rendering failure, or timeout.
    """
    try:
        return await ensure_render_pdf(runtime, spool, spec, ttl_seconds=ttl_seconds, label="problem PDF")
    except RenderPdfError as exc:
        raise ProblemPrintError(str(exc)) from exc


def build_editorial_print_spec(problem: ArenaProblem, author: AuthorInfo, *, brand_name: str) -> RenderJobSpec:
    """Snapshot an editorial with plain public attribution and problem metadata."""
    attribution = None
    if not problem.hide_author_show_source:
        attribution = author.name or "—"
        if author.affiliation_name:
            attribution += f" ({author.affiliation_name})"
    return RenderJobSpec(
        RenderTemplate.DOCUMENT,
        markdown=problem.editorial or "",
        data={
            "heading": f"Problem #{problem.arena_number}: {problem.title}",
            "content_heading": "Editorial",
            "markdown_context": "editorial",
            "metadata": [
                *([{"label": "Author", "value": attribution}] if attribution else []),
                {"label": "Collection", "value": problem.collection.name if problem.collection else "—"},
                {"label": "Categories", "value": ", ".join(sorted(c.name for c in problem.categories)) or "—"},
            ],
        },
        fields={"title": f"{brand_name} - Problem #{problem.arena_number} editorial"},
        footer_credit=f"Powered by {brand_name} v{APP_VERSION}",
        number_pages=True,
    )
