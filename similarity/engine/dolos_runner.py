#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Running the Dolos CLI as a local, contained subprocess.

Dolos only parses: no submitted program is ever compiled or executed. Sources
are written into a private temporary directory under names the engine makes
up, so no part of a source, a participant or a submission identifier reaches a
command line or a path. The process is started without a shell, in its own
process group, and that group is killed when the run ends, however it ends, so
a descendant cannot outlive a timeout or a cancellation. The directory is
removed on every exit path.

Whatever Dolos prints is discarded: its output is never logged, returned or
attached to an error, because nothing guarantees it is free of source text.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import shutil
import signal
import tempfile
from collections.abc import Sequence
from pathlib import Path

from similarity.engine.dolos_output import DOLOS_PARAMETERS, DolosReport, read_report
from similarity.engine.errors import (
    DolosProcessError,
    DolosTimeoutError,
    DolosUnavailableError,
    InvalidInputError,
)

# The only Dolos release whose report format, defaults and edge-case behaviour
# the contract tests have validated. Upgrading means changing this constant and
# the pin in containers/similarity/dolos/ together, then re-running those tests.
VALIDATED_DOLOS_VERSION = "2.9.3"

_VERSION_PATTERN = re.compile(r"^Dolos v(\d+\.\d+\.\d+)\s*$", re.MULTILINE)
_VERSION_TIMEOUT_SECONDS = 30.0
_REPORT_DIRECTORY = "report"
_WORKDIR_PREFIX = "noca-similarity-"


def input_file_name(index: int) -> str:
    """Return the internal name of the ``index``-th source of a run.

    Args:
        index: Zero-based position of the source in the run.

    Returns:
        A name derived from the position alone.
    """
    return f"s{index:06d}.src"


def check_timeout(timeout_seconds: float) -> None:
    """Reject a timeout that cannot bound a run.

    Args:
        timeout_seconds: The caller's limit for one Dolos invocation.

    Raises:
        InvalidInputError: If the value is not a positive finite number.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise InvalidInputError("timeout_seconds must be a positive finite number")


def resolve_executable(executable: str) -> str:
    """Return the absolute path of the Dolos executable.

    Each run starts in its own temporary directory, so a name that depends on
    the current directory would stop resolving between the version probe and
    the first run. It is resolved once, here, against the caller's directory
    and ``PATH``.

    Args:
        executable: Name or path of the Dolos executable.

    Returns:
        An absolute path. A path that names no file is returned as is, and
        fails when it is started.

    Raises:
        DolosUnavailableError: If a bare name is not found on ``PATH``.
    """
    if os.path.dirname(executable):
        return os.path.abspath(executable)
    found = shutil.which(executable)
    if found is None:
        raise DolosUnavailableError("the Dolos executable could not be found")
    return os.path.abspath(found)


async def _run(argv: Sequence[str], cwd: Path | None, timeout_seconds: float) -> tuple[int, bytes]:
    """Run a command to completion, leaving none of its process group behind.

    The group is killed on every exit path, not only when the command itself
    is still running: a command that exits and leaves a descendant holding its
    output open looks like an overrun, and that descendant must die too.

    Returns:
        The exit status and the captured standard output.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise DolosUnavailableError("the Dolos executable could not be started") from exc
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, _ = await process.communicate()
    except TimeoutError as exc:
        raise DolosTimeoutError(f"Dolos did not finish within {timeout_seconds:g} seconds") from exc
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await asyncio.shield(process.wait())
    return process.returncode or 0, stdout


async def probe_version(executable: str) -> str:
    """Ask the Dolos CLI for its version and require the validated one.

    Args:
        executable: Name or path of the Dolos executable.

    Returns:
        The reported version, always ``VALIDATED_DOLOS_VERSION``.

    Raises:
        DolosUnavailableError: If the executable cannot run, does not report
            a version, or reports one the contract was not validated against.
    """
    try:
        status, stdout = await _run([resolve_executable(executable), "--version"], None, _VERSION_TIMEOUT_SECONDS)
    except DolosTimeoutError as exc:
        raise DolosUnavailableError("the Dolos executable did not report its version") from exc
    match = _VERSION_PATTERN.search(stdout.decode("utf-8", errors="replace"))
    if status != 0 or match is None:
        raise DolosUnavailableError("the Dolos executable did not report its version")
    version = match.group(1)
    if version != VALIDATED_DOLOS_VERSION:
        raise DolosUnavailableError(
            f"Dolos {version} is installed but the contract is validated for {VALIDATED_DOLOS_VERSION}"
        )
    return version


def _write_sources(workdir: Path, sources: Sequence[str]) -> list[str]:
    """Write each source under its internal name and return the names."""
    names = []
    for index, source in enumerate(sources):
        name = input_file_name(index)
        (workdir / name).write_bytes(source.encode("utf-8", errors="replace"))
        names.append(name)
    return names


async def run_dolos(
    executable: str,
    parser: str,
    sources: Sequence[str],
    timeout_seconds: float,
) -> DolosReport:
    """Analyze the sources of one language with Dolos and validate its report.

    Args:
        executable: Name or path of the Dolos executable.
        parser: The Dolos parser every source is written for.
        sources: At least two source texts. The ``index``-th one is reported
            under ``input_file_name(index)``.
        timeout_seconds: Wall-clock limit for the Dolos process.

    Returns:
        The validated report, keyed by internal file name.

    Raises:
        InvalidInputError: If fewer than two sources are given.
        DolosUnavailableError: If the executable cannot be found or started.
        DolosProcessError: If Dolos exits with a non-zero status.
        DolosTimeoutError: If Dolos overruns the timeout; its process group is
            killed first.
        DolosOutputError: If the report fails validation.
    """
    if len(sources) < 2:
        raise InvalidInputError("Dolos needs at least two sources to compare")
    executable = resolve_executable(executable)
    workdir = Path(tempfile.mkdtemp(prefix=_WORKDIR_PREFIX))
    try:
        names = _write_sources(workdir, sources)
        argv = [
            executable,
            "run",
            "--language",
            parser,
            "--output-format",
            "csv",
            "--output-destination",
            _REPORT_DIRECTORY,
            "--kgram-length",
            DOLOS_PARAMETERS["kgramLength"],
            "--kgrams-in-window",
            DOLOS_PARAMETERS["kgramsInWindow"],
            *names,
        ]
        status, _ = await _run(argv, workdir, timeout_seconds)
        if status != 0:
            raise DolosProcessError(f"Dolos exited with status {status} for {len(names)} {parser} sources")
        return read_report(workdir / _REPORT_DIRECTORY, names, parser)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
