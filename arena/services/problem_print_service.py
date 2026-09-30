#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Produce Arena problem PDFs through the isolated renderer worker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_problems import ArenaProblem
from arena.services.admin_problem_interaction_service import list_interactions
from arena.services.problem_browse_service import AuthorInfo
from shared.enumerations import ProblemValidatorType
from shared.services.render_problem_image import render_problem_image
from shared.services.render_queue import RenderQueueUnavailableError, enqueue_render, render_error
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.testcase_files import read_testcase_full
from shared.services.valkey_service import ValkeyRuntime

_MAX_WAIT_SECONDS = 30
_POLL_INTERVAL_SECONDS = 1

_ARENA_LOGO = Path(__file__).resolve().parents[1] / "static/img/logo-128x128.png"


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
) -> RenderJobSpec:
    """Snapshot printable content without private test cases or hidden authors.

    Args:
        session: Database session for visible sample interactions.
        problem: Accessible problem with categories, collection, and test cases loaded.
        author: Public attribution resolved by the problem browse service.
        brand_name: Arena's configured public brand name.
        testcase_dir: Arena's test-case directory.

    Returns:
        A normalized job using the booklet's problem template.
    """
    figure, images = render_problem_image(
        problem.problem_image_base64, problem.problem_image_mime, problem.problem_image_caption
    )
    images["arena-logo.png"] = await anyio.to_thread.run_sync(_ARENA_LOGO.read_bytes)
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

    interactive = problem.validator_type is ProblemValidatorType.INTERACTIVE
    samples = []
    interactions = []
    if interactive:
        interactions = [
            {"ordinal": item.ordinal, "transcript": item.transcript, "explanation": item.explanation}
            for item in await list_interactions(session, problem.id)
        ]
    else:
        for case in sorted((case for case in problem.test_cases if case.is_sample), key=lambda case: case.ordinal):
            input_text, output_text = await anyio.to_thread.run_sync(
                read_testcase_full, problem.id, case.ordinal, testcase_dir
            )
            samples.append({"input": input_text, "output": output_text, "explanation": case.explanation})

    title = f"Problem #{problem.arena_number}: {problem.title}"
    data: dict[str, Any] = {
        "page_header": {"brand": brand_name, "title": title},
        "page_logo": {"name": "arena-logo.png"},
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
        ProblemPrintError: On a queue outage, rendering failure, or timeout.
    """
    render_hash = spec.render_hash
    cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(min(ttl_seconds, _MAX_WAIT_SECONDS)):
            await anyio.to_thread.run_sync(spool.materialize, spec)
            await enqueue_render(runtime, render_hash, ttl_seconds=ttl_seconds)
            while True:
                cached = await anyio.to_thread.run_sync(spool.cached_pdf, render_hash)
                if cached is not None:
                    return cached
                if await render_error(runtime, render_hash):
                    raise ProblemPrintError("The problem PDF could not be rendered. Please try again.")
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    except RenderQueueUnavailableError as exc:
        raise ProblemPrintError("PDF rendering is temporarily unavailable. Please try again.") from exc
    except TimeoutError as exc:
        raise ProblemPrintError("The problem PDF is still being generated. Please try again shortly.") from exc
