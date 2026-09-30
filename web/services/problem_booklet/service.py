#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build a contest's problem booklet from renderer output.

The booklet is a sequence of *parts*: the cover, the rules page, then each
problem (see :mod:`web.services.problem_booklet.problems`). A part is either
one render job in the spool (see :mod:`shared.services.render_spool`) or an
uploaded PDF statement inserted as it is. Web materializes the jobs, enqueues
the ones not yet cached, and -- once every part is available -- concatenates
them into one A4 PDF with pypdf, scaling uploaded pages to A4. Nothing here
launches a browser.

State is never stored: the part list is recomputed from the database on every
call, and each part's hash says where its PDF is (or will be). A part is:

- ``ready`` -- its PDF is cached, or it is an uploaded PDF that exists;
- ``failed`` -- the renderer left a failure note, or an uploaded PDF is gone;
- ``pending`` -- its deadline marker is live, so a renderer will pick it up;
- ``stalled`` -- none of the above (the deadline passed, or Valkey lost the
  job); requesting the booklet again re-enqueues it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import anyio
from pypdf import PdfWriter
from pypdf.errors import PyPdfError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_languages as contest_languages_table
from shared.services.render_queue import enqueue_render, render_error, render_pending
from shared.services.render_spool import RenderSpool
from shared.services.valkey_service import ValkeyRuntime
from web.models.contest import Contest
from web.models.language import Language
from web.services.problem_booklet.content import build_cover_spec, build_rules_spec
from web.services.problem_booklet.parts import BookletPart
from web.services.problem_booklet.pdf_pages import append_a4, stamp_page_numbers
from web.services.problem_booklet.problems import problem_parts


class PartState(StrEnum):
    """Render state of one booklet part."""

    READY = "ready"
    PENDING = "pending"
    FAILED = "failed"
    STALLED = "stalled"


@dataclass(frozen=True, slots=True)
class PartStatus:
    """A part and its current render state."""

    part: BookletPart
    state: PartState
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BookletStatus:
    """The render state of every part, and the booklet's overall state."""

    parts: tuple[PartStatus, ...]

    @property
    def state(self) -> PartState:
        """Overall state: any failure wins, then any stall, then any pending part."""
        states = {status.state for status in self.parts}
        for state in (PartState.FAILED, PartState.STALLED, PartState.PENDING):
            if state in states:
                return state
        return PartState.READY

    @property
    def ready_count(self) -> int:
        """Number of parts already rendered."""
        return sum(status.state is PartState.READY for status in self.parts)


async def _contest_languages(session: AsyncSession, contest: Contest) -> list[Language]:
    result = await session.execute(
        select(Language)
        .join(contest_languages_table, Language.id == contest_languages_table.c.language_id)
        .where(contest_languages_table.c.contest_id == contest.id)
        .order_by(Language.name)
    )
    return list(result.scalars().all())


async def booklet_parts(
    session: AsyncSession, contest: Contest, *, statement_dir: Path, testcase_dir: Path
) -> list[BookletPart]:
    """Return the booklet's parts, in print order.

    Args:
        session: Database session.
        contest: The contest.
        statement_dir: ``NOCA_WEB_PROBLEM_STATEMENT_DIR``.
        testcase_dir: ``NOCA_PROBLEM_TESTCASE_DIR``.

    Returns:
        The cover, the rules-and-languages page, then every problem's parts.
    """
    languages = await _contest_languages(session, contest)
    return [
        BookletPart("Cover", spec=build_cover_spec(contest)),
        BookletPart("Rules and languages", spec=build_rules_spec(contest, languages)),
        *await problem_parts(session, contest, languages, statement_dir=statement_dir, testcase_dir=testcase_dir),
    ]


async def booklet_status(runtime: ValkeyRuntime, spool: RenderSpool, parts: Sequence[BookletPart]) -> BookletStatus:
    """Report where each part stands, without changing anything.

    Args:
        runtime: Connected Valkey runtime.
        spool: The render spool.
        parts: The booklet's parts.

    Returns:
        The per-part and overall status.
    """
    statuses: list[PartStatus] = []
    for part in parts:
        if part.pdf_path is not None:
            exists = await anyio.to_thread.run_sync(part.pdf_path.is_file)
            statuses.append(
                PartStatus(part, PartState.READY)
                if exists
                else PartStatus(part, PartState.FAILED, "The uploaded statement file is missing")
            )
            continue
        assert part.render_hash is not None
        if await anyio.to_thread.run_sync(spool.cached_pdf, part.render_hash) is not None:
            statuses.append(PartStatus(part, PartState.READY))
        elif (error := await render_error(runtime, part.render_hash)) is not None:
            statuses.append(PartStatus(part, PartState.FAILED, error))
        elif await render_pending(runtime, part.render_hash):
            statuses.append(PartStatus(part, PartState.PENDING))
        else:
            statuses.append(PartStatus(part, PartState.STALLED))
    return BookletStatus(tuple(statuses))


async def request_booklet(
    runtime: ValkeyRuntime, spool: RenderSpool, parts: Sequence[BookletPart], *, job_ttl_seconds: int
) -> BookletStatus:
    """Materialize every part and enqueue the ones not yet rendered.

    Idempotent: cached parts are left alone and a part already waiting is not
    queued twice. A failed part is retried.

    Args:
        runtime: Connected Valkey runtime.
        spool: The render spool.
        parts: The booklet's parts.
        job_ttl_seconds: Deadline of each enqueued job.

    Returns:
        The status right after enqueueing.

    Raises:
        RenderQueueUnavailableError: When Valkey cannot take the jobs.
    """
    for part in parts:
        if part.spec is None:
            continue
        render_hash = await anyio.to_thread.run_sync(spool.materialize, part.spec)
        if await anyio.to_thread.run_sync(spool.cached_pdf, render_hash) is None:
            await enqueue_render(runtime, render_hash, ttl_seconds=job_ttl_seconds)
    return await booklet_status(runtime, spool, parts)


class BookletAssemblyError(RuntimeError):
    """Raised when a part cannot be read into the booklet."""


def _merge(spool: RenderSpool, parts: Sequence[BookletPart], destination: Path, title: str) -> None:
    writer = PdfWriter()
    # Page 1 is the first page after the first part (the cover), whatever the
    # cover's length.
    first_numbered: int | None = None
    for index, part in enumerate(parts):
        if index == 1:
            first_numbered = len(writer.pages)
        if part.pdf_path is not None:
            try:
                append_a4(writer, part.pdf_path)
            except (OSError, PyPdfError) as exc:
                raise BookletAssemblyError(f"{part.label}: the uploaded PDF could not be read") from exc
            continue
        assert part.render_hash is not None
        pdf = spool.cached_pdf(part.render_hash)
        if pdf is None:
            raise BookletAssemblyError(f"{part.label}: the rendered part is no longer in the cache")
        writer.append(str(pdf))
    if first_numbered is not None:
        stamp_page_numbers(writer, first_page=first_numbered)
    writer.add_metadata({"/Title": title, "/Producer": "NOCA"})
    with open(destination, "wb") as stream:
        writer.write(stream)


async def write_booklet(spool: RenderSpool, parts: Sequence[BookletPart], destination: Path, *, title: str) -> None:
    """Concatenate the parts into one A4 PDF at ``destination``.

    Args:
        spool: The render spool.
        parts: The booklet's parts; every one must be ready.
        destination: Output path.
        title: PDF document title.

    Raises:
        BookletAssemblyError: When a rendered part left the cache or an
            uploaded PDF is missing or unreadable.
    """
    await anyio.to_thread.run_sync(_merge, spool, parts, destination, title)
