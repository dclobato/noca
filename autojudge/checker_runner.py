#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Run one output-checker attempt in an already prepared checker container (#381).

An attempt has two phases:

1. **Staging**, before the checker exists: clean the isolate box, remove the
   previous run's stdout/stderr/meta files (so an old exit status can never be
   read), recreate ``/data``, copy the case's file set into it, and initialise a
   fresh box (fresh box ``/tmp``). Any failure here is a staging failure.
2. **Running** the compiled checker under isolate, without the contestant's
   limits, with ``/data`` bound read-write and the job's environment. Its stdout
   and stderr are drained to the end, whatever their size, while only the first
   256 KiB and 16 KiB are kept, so capture can never block the checker or change
   its verdict. The verdict comes from the freshly written isolate metadata,
   never from the exec's own exit code.

The container lifecycle -- acquiring, copying the artifact once, reuse after a
clean AC, discarding before a retry -- belongs to :mod:`autojudge.checker_case`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass

import docker
from docker.models.containers import Container

from autojudge.checker_staging import build_checker_data_archive
from autojudge.checker_verdict import (
    OPERATIONAL_FAILURE,
    STAGING_FAILURE,
    WATCHDOG_FAILURE,
    CheckerClassification,
    classify_checker_exit,
)
from autojudge.container_io import _get_file_text_safe
from autojudge.docker_interactive_endpoint import DockerExecEndpoint
from autojudge.languages import LanguageConfig
from autojudge.sandbox import (
    ISOLATE_META_PATH,
    _parse_isolate_meta,
    _sync_isolate_cleanup,
    _sync_isolate_init,
    _sync_reset_run_artifacts,
    build_validator_isolate_command,
)
from autojudge.testcase_snapshot import SnapshotCase
from autojudge.types import IsolateMeta

logger = logging.getLogger(__name__)

#: Retained checker stdout per attempt; beyond it ``stdout_truncated`` is set.
CHECKER_STDOUT_CAP_BYTES = 256 * 1024
#: Retained checker stderr per attempt; no flag and no marker, by contract.
CHECKER_STDERR_CAP_BYTES = 16 * 1024
CHECKER_DATA_PATH = "/data"
_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class CheckerAttemptResult:
    """One checker attempt: its outcome, measurements and bounded streams.

    The process fields stay ``None`` for an attempt that never started (staging)
    or whose metadata could not be read.
    """

    classification: CheckerClassification
    exit_code: int | None = None
    exit_signal: int | None = None
    wall_time_ms: int | None = None
    memory_kb: int | None = None
    stdout_bytes: int | None = None
    stdout_excerpt: bytes = b""
    stdout_truncated: bool = False
    stderr_excerpt: bytes = b""
    error: BaseException | None = None


class _StreamCapture:
    """Drain one output stream to its end, keeping only a bounded prefix."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self.kept = bytearray()
        self.total = 0

    async def drain(self, read: Callable[[int], Awaitable[bytes]]) -> None:
        """Read until end-of-stream; bytes past the cap are counted, not kept."""
        while chunk := await read(_READ_CHUNK_BYTES):
            self.total += len(chunk)
            room = self._cap - len(self.kept)
            if room > 0:
                self.kept += chunk[:room]

    @property
    def truncated(self) -> bool:
        """Whether the stream produced more than the retained prefix."""
        return self.total > self._cap


def _sync_stage(container: Container, archive: bytes) -> None:
    """Reset the box and the run artifacts, then stage ``/data`` from ``archive``.

    Raises:
        RuntimeError: If any step fails; the caller reports a staging failure.
    """
    with suppress(Exception):
        _sync_isolate_cleanup(container)
    _sync_reset_run_artifacts(container)
    result = container.exec_run(
        ["sh", "-c", f"rm -rf {CHECKER_DATA_PATH} && mkdir -m 0777 {CHECKER_DATA_PATH}"], user="root"
    )
    if result.exit_code != 0:
        output = (result.output or b"").decode(errors="replace")
        raise RuntimeError(f"Could not recreate {CHECKER_DATA_PATH}: {output}")
    if not container.put_archive("/", archive):
        raise RuntimeError(f"Could not copy the checker inputs into {CHECKER_DATA_PATH}")
    _sync_isolate_init(container)


def _parse_meta(meta_text: str | None, isolate_exit_code: int | None) -> IsolateMeta | None:
    """Parse the checker's isolate metadata, or return ``None`` when unusable."""
    if meta_text is None:
        return None
    try:
        return _parse_isolate_meta(meta_text, isolate_exit_code=isolate_exit_code or 0)
    except Exception as exc:
        logger.error("Output checker isolate metadata is unusable: %s", exc)
        return None


async def run_checker_attempt(
    *,
    container_id: str,
    language: LanguageConfig,
    case: SnapshotCase,
    contestant_output: bytes,
    environment: dict[str, str],
    docker_client: docker.DockerClient,
    executor: ThreadPoolExecutor,
    watchdog_seconds: float,
) -> CheckerAttemptResult:
    """Stage one case and run the checker on it once.

    Args:
        container_id: Checker run container holding the compiled checker.
        language: The checker's language.
        case: The case from the job's snapshot.
        contestant_output: The last repetition's complete stdout.
        environment: The checker environment with problem limits and submission language.
        docker_client: Synchronous Docker client.
        executor: ThreadPoolExecutor for Docker SDK calls.
        watchdog_seconds: Emergency wall-clock limit of this attempt.

    Returns:
        CheckerAttemptResult: Never raises for an attempt-level failure; it is
        classified instead. Cancellation propagates.
    """
    loop = asyncio.get_running_loop()
    try:
        container = await loop.run_in_executor(executor, docker_client.containers.get, container_id)
        archive = build_checker_data_archive(case, contestant_output)
        await loop.run_in_executor(executor, _sync_stage, container, archive)
    except Exception as exc:
        return CheckerAttemptResult(STAGING_FAILURE, error=exc)

    try:
        endpoint = await DockerExecEndpoint.start(
            docker_client=docker_client,
            container_id=container_id,
            command=build_validator_isolate_command(container, language, environment, extra_dirs=(CHECKER_DATA_PATH,)),
            executor=executor,
        )
    except Exception as exc:
        return CheckerAttemptResult(OPERATIONAL_FAILURE, error=exc)

    stdout = _StreamCapture(CHECKER_STDOUT_CAP_BYTES)
    stderr = _StreamCapture(CHECKER_STDERR_CAP_BYTES)
    try:
        async with asyncio.timeout(watchdog_seconds):
            await endpoint.close_stdin()
            await asyncio.gather(stdout.drain(endpoint.read_stdout), stderr.drain(endpoint.read_stderr))
            isolate_exit_code, _ = await endpoint.wait()
    except TimeoutError:
        # Docker cannot kill one exec, so stopping the checker kills its container;
        # the caller discards it before any retry.
        with suppress(Exception):
            await endpoint.terminate()
        return CheckerAttemptResult(
            WATCHDOG_FAILURE,
            stdout_bytes=stdout.total,
            stdout_excerpt=bytes(stdout.kept),
            stdout_truncated=stdout.truncated,
            stderr_excerpt=bytes(stderr.kept),
        )
    except Exception as exc:
        return CheckerAttemptResult(OPERATIONAL_FAILURE, error=exc)

    meta_text = await loop.run_in_executor(executor, _get_file_text_safe, container, ISOLATE_META_PATH, 32 * 1024)
    meta = _parse_meta(meta_text, isolate_exit_code)
    classification = classify_checker_exit(meta, stream_failed=endpoint.reader_error is not None)
    return CheckerAttemptResult(
        classification,
        exit_code=meta.exit_code if meta is not None else None,
        exit_signal=meta.exit_signal if meta is not None else None,
        wall_time_ms=meta.wall_time_ms if meta is not None else None,
        memory_kb=meta.memory_kb if meta is not None else None,
        stdout_bytes=stdout.total,
        stdout_excerpt=bytes(stdout.kept),
        stdout_truncated=stdout.truncated,
        stderr_excerpt=bytes(stderr.kept),
        error=endpoint.reader_error,
    )
