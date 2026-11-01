#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Renderer worker process.

Pops render hashes from ``render:queue:pending``, renders each spooled job to
A4 PDF in headless Chromium, and publishes the result to the spool cache.

Entry point: ``main`` (console script ``noca-renderer``).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import shlex
import signal
import sys
from datetime import UTC, datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

from renderer.browser import PdfPrinter, RenderError
from renderer.config import settings
from renderer.page import build_page
from shared.app_logging import configure_logging, log_settings
from shared.enumerations import Environment
from shared.services.pdf_footer import stamp_footer
from shared.services.render_queue import RenderAttempt, attempt_is_current, dequeue_render, finish_render
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderSpoolError, RenderTemplate, is_render_hash
from shared.services.startup_wait import wait_for_valkey
from shared.services.valkey_service import (
    ValkeyRuntime,
    WorkerClass,
    mark_worker_offline,
    prune_all_stale_workers,
    publish_worker_last_job,
    resolve_worker_id,
    worker_presence_loop,
)
from shared.services.worker_heartbeat import heartbeat_loop, remove_heartbeat, touch_heartbeat

try:
    APP_VERSION = version("noca-renderer")
except PackageNotFoundError:
    APP_VERSION = "dev"

logger = logging.getLogger(__name__)

#: Seconds between render spool prune passes.
PRUNE_INTERVAL_SECONDS = 3600.0


class JobOutcome(StrEnum):
    """What happened to one dequeued job."""

    RENDERED = "rendered"
    CACHED = "cached"
    EXPIRED = "expired"
    FAILED = "failed"
    MALFORMED = "malformed"


def _with_footer(pdf: bytes, spec: RenderJobSpec) -> bytes:
    """Stamp the footer ``spec`` asks for onto the printed ``pdf``.

    Page numbers go on only when the output has more than one page: a single
    page numbered "1" says nothing.

    Raises:
        RenderError: When the printed PDF cannot be read back.
    """
    if not spec.footer_credit and not spec.number_pages:
        return pdf
    try:
        # Preserve Chromium object IDs; a full clone can allocate extra objects
        # and trigger pypdf's comparison against the original trailer size.
        writer = PdfWriter(PdfReader(io.BytesIO(pdf)), incremental=True)
        stamp_footer(
            writer.pages,
            credit=spec.footer_credit or None,
            number_pages=spec.number_pages and len(writer.pages) > 1,
        )
        out = io.BytesIO()
        writer.write(out)
    except PyPdfError as exc:
        raise RenderError(f"Could not stamp the page footer: {exc}") from exc
    return out.getvalue()


async def process_job(
    entry: str,
    valkey_runtime: ValkeyRuntime,
    spool: RenderSpool,
    printer: PdfPrinter,
    *,
    error_ttl_seconds: int,
) -> JobOutcome:
    """Render one dequeued attempt and settle its Valkey state.

    Settling is conditional on the attempt still owning its job's marker, so
    an attempt that outlived its deadline cannot clear or fail a newer retry.

    Args:
        entry: The dequeued queue entry (``<hash>:<attempt token>``).
        valkey_runtime: Connected Valkey runtime.
        spool: The spool the job lives in.
        printer: The Chromium printer.
        error_ttl_seconds: Lifetime of a failure note.

    Returns:
        The attempt's outcome.
    """
    attempt = RenderAttempt.parse(entry)
    if attempt is None or not is_render_hash(attempt.render_hash):
        logger.warning("Discarding malformed render queue entry %r", entry)
        return JobOutcome.MALFORMED
    render_hash = attempt.render_hash

    if spool.cached_pdf(render_hash) is not None:
        # Rendered by an earlier attempt for the same content.
        await finish_render(valkey_runtime, attempt, error=None, error_ttl_seconds=error_ttl_seconds)
        spool.discard_job(render_hash)
        return JobOutcome.CACHED

    if not await attempt_is_current(valkey_runtime, attempt):
        # Past its deadline, or superseded by a retry: nobody is waiting for
        # this attempt, so do not spend a Chromium on it. The job directory
        # stays for the current attempt (or the next request) to reuse.
        logger.info("Skipping render %s: its attempt is no longer current", render_hash)
        return JobOutcome.EXPIRED

    try:
        spec = spool.load_job(render_hash)
        if spec.template == RenderTemplate.SUBMISSIONS_HISTORY:
            rendered = await printer.print_page(build_page(spec), enforce_page_limit=False)
        else:
            rendered = await printer.print_page(build_page(spec))
        pdf = _with_footer(rendered, spec)
    except (RenderSpoolError, RenderError) as exc:
        logger.warning("Render %s failed: %s", render_hash, exc)
        if not await finish_render(valkey_runtime, attempt, error=str(exc), error_ttl_seconds=error_ttl_seconds):
            logger.info("Render %s failure not recorded: a newer attempt owns the job", render_hash)
        return JobOutcome.FAILED

    # A PDF is content-addressed, so publishing it is right even for a stale
    # attempt; only the marker and failure note belong to the current one.
    spool.publish_pdf(render_hash, pdf)
    await finish_render(valkey_runtime, attempt, error=None, error_ttl_seconds=error_ttl_seconds)
    spool.discard_job(render_hash)
    logger.info("Rendered %s (%d bytes)", render_hash, len(pdf))
    return JobOutcome.RENDERED


async def _dequeue_loop(
    valkey_runtime: ValkeyRuntime,
    spool: RenderSpool,
    printer: PdfPrinter,
    stop_event: asyncio.Event,
    worker_id: str,
) -> None:
    """Poll the render queue and process jobs until ``stop_event`` is set."""
    logger.info("Dequeue loop started")
    while not stop_event.is_set():
        try:
            entry = await dequeue_render(valkey_runtime)
        except Exception:
            logger.exception("Failed to dequeue render job")
            entry = None

        if entry is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=settings.RENDERER_POLL_INTERVAL_SECONDS)
            continue

        try:
            await publish_worker_last_job(valkey_runtime, worker_class=WorkerClass.RENDERER, worker_id=worker_id)
        except Exception as exc:
            logger.warning("Failed to publish last-job timestamp: %s", exc)

        try:
            await process_job(
                entry,
                valkey_runtime,
                spool,
                printer,
                error_ttl_seconds=settings.RENDERER_ERROR_TTL_SECONDS,
            )
        except Exception:
            # The deadline marker stays until its TTL; the producer's next
            # request re-enqueues after that.
            logger.exception("Failed to process render queue entry %s", entry)

    logger.info("Dequeue loop stopped")


async def _prune_loop(
    spool: RenderSpool,
    stop_event: asyncio.Event,
    *,
    cache_max_age_days: int,
    interval_seconds: float = PRUNE_INTERVAL_SECONDS,
) -> None:
    """Prune the spool at startup and then every ``interval_seconds``.

    Args:
        spool: The spool to prune.
        stop_event: Ends the loop when set.
        cache_max_age_days: Idle age after which a cached PDF goes; 0 keeps them.
        interval_seconds: Pause between passes.
    """
    cache_max_age_seconds = cache_max_age_days * 86400 if cache_max_age_days else None
    while not stop_event.is_set():
        try:
            result = await asyncio.to_thread(spool.prune, cache_max_age_seconds=cache_max_age_seconds)
            if result.pdfs or result.jobs:
                logger.info("Pruned the spool: %d cached PDF(s), %d abandoned job(s)", result.pdfs, result.jobs)
        except Exception:
            logger.exception("Failed to prune the render spool")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)


async def run_renderer_worker() -> None:
    """Boot resources, run the dequeue loop, then shut down gracefully."""
    logger.info("*" * 80)
    logger.info(r"__________________  ______               _                    ".center(80))
    logger.info(r"| ___ \  _  \  ___| | ___ \             | |                   ".center(80))
    logger.info(r"| |_/ / | | | |_    | |_/ /___ _ __   __| | ___ _ __ ___ _ __ ".center(80))
    logger.info(r"|  __/| | | |  _|   |    // _ \ '_ \ / _` |/ _ \ '__/ _ \ '__|".center(80))
    logger.info(r"| |   | |/ /| |     | |\ \  __/ | | | (_| |  __/ | |  __/ |   ".center(80))
    logger.info(r"\_|   |___/ \_|     \_| \_\___|_| |_|\__,_|\___|_|  \___|_|   ".center(80))
    logger.info(" " * 80)
    banner = f"Starting renderer worker (version {APP_VERSION}, environment {settings.ENVIRONMENT.value})"
    logger.info(banner.center(80, " "))
    logger.info("| Initializing services |".center(80, "-"))
    log_settings(logger, settings)

    worker_id = resolve_worker_id(settings.RENDERER_WORKER_ID)
    started_at = datetime.now(UTC)
    spool = RenderSpool(Path(settings.SPOOL_DIR))
    spool.jobs_dir.mkdir(parents=True, exist_ok=True)
    spool.cache_dir.mkdir(parents=True, exist_ok=True)
    logger.info("- Spool: %s", spool.root)

    await wait_for_valkey(settings.valkey_url, timeout_s=settings.STARTUP_TIMEOUT_SECONDS, logger=logger)
    valkey_runtime = ValkeyRuntime(
        valkey_url=settings.valkey_url,
        healthcheck_interval_s=settings.VALKEY_HEALTHCHECK_INTERVAL_SECONDS,
    )
    await valkey_runtime.start()
    logger.info("- Valkey runtime started")
    logger.info("- Worker id: %s", worker_id)

    printer = PdfPrinter(
        sandbox=settings.RENDERER_CHROMIUM_SANDBOX,
        timeout_seconds=settings.RENDERER_RENDER_TIMEOUT_SECONDS,
        max_pages=settings.RENDERER_MAX_PAGES,
    )
    await printer.start()

    heartbeat_file = Path(settings.RENDERER_HEARTBEAT_FILE)
    touch_heartbeat(heartbeat_file)
    logger.info("- Heartbeat file: %s", heartbeat_file)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(signame: str) -> None:
        logger.info("Received %s — initiating graceful shutdown", signame)
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_shutdown, sig.name)

    logger.info("| Renderer worker running |".center(80, "-"))
    try:
        await asyncio.gather(
            _dequeue_loop(valkey_runtime, spool, printer, stop_event, worker_id),
            _prune_loop(spool, stop_event, cache_max_age_days=settings.RENDERER_CACHE_MAX_AGE_DAYS),
            heartbeat_loop(
                heartbeat_file,
                interval_seconds=settings.RENDERER_HEARTBEAT_INTERVAL_SECONDS,
                stop_event=stop_event,
            ),
            worker_presence_loop(
                valkey_runtime,
                worker_class=WorkerClass.RENDERER,
                worker_id=worker_id,
                started_at=started_at,
                interval_seconds=settings.RENDERER_PRESENCE_INTERVAL_SECONDS,
                ttl_seconds=settings.RENDERER_PRESENCE_TTL_SECONDS,
                stop_event=stop_event,
            ),
        )
    finally:
        remove_heartbeat(heartbeat_file)
        with contextlib.suppress(Exception):
            await mark_worker_offline(valkey_runtime, worker_class=WorkerClass.RENDERER, worker_id=worker_id)
            await prune_all_stale_workers(valkey_runtime)
        await printer.stop()
        await valkey_runtime.stop()
        logger.info("Renderer worker stopped")


def _run_renderer_process() -> None:
    """Run the worker process (the watchfiles reload target in development)."""
    configure_logging(logging_level=settings.resolved_log_level)
    try:
        asyncio.run(run_renderer_worker())
    except Exception:
        logger.exception("Renderer worker failed")
        sys.exit(1)


def main() -> None:
    """Console-script entry point (``noca-renderer``)."""
    if settings.ENVIRONMENT == Environment.DEVELOPMENT:
        try:
            from watchfiles import run_process
        except ImportError:
            raise RuntimeError(
                "watchfiles is required for renderer worker hot-reload in development. "
                "Install it with: uv sync --extra dev"
            ) from None
        worker_command = shlex.join(
            [
                sys.executable,
                "-c",
                "from renderer.worker import _run_renderer_process; _run_renderer_process()",
            ]
        )
        try:
            run_process("renderer", "shared", target=worker_command, target_type="command")
        except KeyboardInterrupt:
            logger.info("Development reload supervisor stopped")
    else:
        _run_renderer_process()


if __name__ == "__main__":
    main()
