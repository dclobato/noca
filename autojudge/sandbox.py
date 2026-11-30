#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""
Isolate sandbox management for the run phase.

Provides synchronous helpers (to run inside ThreadPoolExecutor) that:
- initialise and clean up the isolate box
- construct the isolate --run command with resource limits
- parse the isolate meta file into a structured IsolateMeta result
- read kernel-recorded peak PID counts from the cgroup filesystem

All functions operate on a live Container object and are intended to be
dispatched via asyncio.get_running_loop().run_in_executor().
"""

import json
import logging
import shlex
from typing import cast

from docker.models.containers import Container

from autojudge.box_registry import registry as box_registry
from autojudge.config import settings
from autojudge.languages import SANDBOX_DIR, STDERR_PATH, STDOUT_PATH, LanguageConfig
from autojudge.types import IsolateError, IsolateMeta, ProblemLimits

logger = logging.getLogger(__name__)

ISOLATE_META_PATH = f"{SANDBOX_DIR}/isolate-meta.txt"


def _box_id_for(container: Container) -> int:
    """Return the isolate box-id assigned to this container at creation time."""
    return box_registry.get(container.id)


def _isolate_pids_peak_path(box_id: int) -> str:
    """Return the kernel pids.peak path for the given isolate box's cgroup."""
    return f"/sys/fs/cgroup/box-{box_id}/pids.peak"


def _sync_isolate_init(container: Container) -> None:
    """
    Initialise the isolate box inside a run container.

    Args:
        container: Live pool container.

    Raises:
        IsolateError: If isolate --init returns a non-zero exit code.
    """
    result = container.exec_run(_isolate_base_cmd(_box_id_for(container)) + ["--init"], user="root")
    if result.exit_code != 0:
        output = (result.output or b"").decode(errors="replace")
        raise IsolateError(f"isolate --init failed: {output}")


def _sync_isolate_cleanup(container: Container) -> None:
    """
    Clean up the isolate box inside a run container.

    Args:
        container: Live pool container.
    """
    container.exec_run(_isolate_base_cmd(_box_id_for(container)) + ["--cleanup"], user="root")


def _sync_reset_run_artifacts(container: Container) -> None:
    """
    Remove stale stdout, stderr and meta files before a new run.

    Args:
        container: Live pool container.

    Raises:
        IsolateError: If the rm command fails.
    """
    quoted_paths = " ".join(shlex.quote(path) for path in (STDOUT_PATH, STDERR_PATH, ISOLATE_META_PATH))
    result = container.exec_run(["sh", "-c", f"rm -f {quoted_paths}"], user="root")
    if result.exit_code != 0:
        output = (result.output or b"").decode(errors="replace")
        raise IsolateError(f"Failed to reset run artifacts: {output}")


def _sync_run_isolate(
    container: Container,
    language: LanguageConfig,
    limits: ProblemLimits,
    cpu_limit_s: float,
    wall_limit_s: float,
    output_limit_bytes: int,
) -> int:
    """
    Execute isolate --run inside the container.

    Args:
        container: Live pool container.
        language: Language configuration used to build run_cmd and extra dirs.
        limits: Problem resource limits (memory, pids).
        cpu_limit_s: CPU time limit in seconds.
        wall_limit_s: Wall-clock time limit in seconds.
        output_limit_bytes: Maximum stdout file size in bytes.

    Returns:
        The exit code returned by the isolate process.
    """
    cmd = _isolate_base_cmd(_box_id_for(container)) + [
        f"--meta={ISOLATE_META_PATH}",
        f"--stdin={SANDBOX_DIR}/input",
        f"--stdout={STDOUT_PATH}",
        f"--stderr={STDERR_PATH}",
        f"--time={cpu_limit_s:.3f}",
        f"--wall-time={wall_limit_s:.3f}",
        f"--cg-mem={limits.memory_limit_kb}",
        f"--processes={limits.pids_limit}",
        f"--fsize={max(1, (output_limit_bytes + 1023) // 1024)}",
        f"--dir={SANDBOX_DIR}={SANDBOX_DIR}:rw",
    ]
    cmd.extend(_runtime_isolate_dirs(language))
    cmd.extend(
        [
            f"--chdir={SANDBOX_DIR}",
            "--run",
            "--",
            *language.run_cmd,
        ]
    )
    result = container.exec_run(cmd, user="root", demux=False)
    return cast(int, result.exit_code)


def build_interactive_isolate_command(
    container: Container,
    language: LanguageConfig,
    limits: ProblemLimits,
) -> list[str]:
    """Build an attached isolate command with memory and PID enforcement only."""
    command = _isolate_base_cmd(_box_id_for(container)) + [
        f"--meta={ISOLATE_META_PATH}",
        f"--cg-mem={limits.memory_limit_kb}",
        f"--processes={limits.pids_limit}",
        f"--dir={SANDBOX_DIR}={SANDBOX_DIR}:rw",
    ]
    command.extend(_runtime_isolate_dirs(language))
    command.extend([f"--chdir={SANDBOX_DIR}", "--run", "--", *language.run_cmd])
    return command


def build_validator_isolate_command(
    container: Container,
    language: LanguageConfig,
    environment: dict[str, str] | None = None,
    extra_dirs: tuple[str, ...] = (),
) -> list[str]:
    """Build an attached isolate command without contestant resource limits.

    Args:
        environment: Variables the validator reads. They must be forwarded through
            isolate, which starts the sandboxed process with an empty environment:
            variables set on the enclosing Docker exec never reach the validator.
        extra_dirs: Further container directories to bind read-write at the same
            path inside the box -- the output checker's ``/data`` (#381).
    """
    command = _isolate_base_cmd(_box_id_for(container)) + [
        f"--meta={ISOLATE_META_PATH}",
        "--processes",
        f"--dir={SANDBOX_DIR}={SANDBOX_DIR}:rw",
        *(f"--dir={path}={path}:rw" for path in extra_dirs),
    ]
    for name, value in sorted((environment or {}).items()):
        command.append(f"--env={name}={value}")
    command.extend(_runtime_isolate_dirs(language))
    command.extend([f"--chdir={SANDBOX_DIR}", "--run", "--", *language.run_cmd])
    return command


def _read_isolate_cgroup_peak_pids(container: Container) -> int | None:
    """
    Read the kernel-recorded peak PID count for the active isolate box.

    Args:
        container: Live pool container.

    Returns:
        Peak PID count, or None if the file is missing or unparseable.
    """
    pids_peak_path = _isolate_pids_peak_path(_box_id_for(container))
    result = container.exec_run(
        ["sh", "-c", f"cat {shlex.quote(pids_peak_path)}"],
        user="root",
    )
    if result.exit_code != 0:
        return None

    raw_value = (result.output or b"").decode(errors="replace").strip()
    if not raw_value:
        return None

    try:
        return int(raw_value)
    except ValueError:
        logger.warning("Invalid isolate pids.peak value")
        logger.warning(json.dumps({"path": pids_peak_path, "value": raw_value}, indent=2))
        return None


def _resolve_peak_pids(meta_peak_pids: int | None, cgroup_peak_pids: int | None) -> int | None:
    """Prefer isolate meta, but fall back to the kernel cgroup peak when needed."""
    if meta_peak_pids is not None:
        return meta_peak_pids
    return cgroup_peak_pids


def _isolate_base_cmd(box_id: int) -> list[str]:
    """Return the base isolate command with the container's box ID and cgroup flags."""
    return [
        settings.ISOLATE_BINARY_PATH,
        f"--box-id={box_id}",
        "--cg",
        "--silent",
    ]


def _runtime_isolate_dirs(language: LanguageConfig) -> list[str]:
    """Return extra read-only directory bindings needed by runtime-based languages."""
    if language.id in {"python3", "pypy3", "javascript", "c-sharp", "php"}:
        return [
            "--dir=/etc=/etc",
            "--dir=/lib=/lib",
            "--dir=/lib64=/lib64",
            "--dir=/usr=/usr",
        ]

    # Scala ships a self-contained fat jar, so it needs exactly the JVM bind set and
    # nothing Scala-specific. OCaml compiles to a native binary and needs no binds at all.
    if language.id in {"java", "kotlin", "scala"}:
        return [
            "--dir=/etc=/etc",
            "--dir=/lib=/lib",
            "--dir=/lib64=/lib64",
            "--dir=/usr=/usr",
            "--dir=/opt=/opt",
        ]

    return []


def _parse_isolate_meta(meta_text: str, *, isolate_exit_code: int) -> IsolateMeta:
    """
    Parse the isolate meta file text into an IsolateMeta struct.

    Args:
        meta_text: Raw text content of the meta file.
        isolate_exit_code: The exit code returned by the isolate process itself.

    Returns:
        Parsed IsolateMeta.

    Raises:
        IsolateError: If isolate reported an internal error or required fields are absent.
    """
    raw: dict[str, str] = {}
    for line in meta_text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        raw[key.strip()] = value.strip()

    status = raw.get("status")
    if isolate_exit_code > 1 or status == "XX":
        raise IsolateError(raw.get("message") or "isolate reported an internal error")

    if "time-wall" not in raw and status != "XX":
        raise IsolateError("isolate meta file is missing time-wall")

    if "exitcode" not in raw and "exitsig" not in raw and status not in {None, "TO"}:
        raise IsolateError("isolate meta file is missing both exitcode and exitsig")

    wall_time_ms = _seconds_text_to_ms(raw.get("time-wall"))
    cpu_time_ms = _seconds_text_to_ms(raw.get("time"))

    memory_kb = None
    if "cg-mem" in raw:
        memory_kb = _parse_int_field(raw["cg-mem"], field_name="cg-mem")
    elif "max-rss" in raw:
        memory_kb = _parse_int_field(raw["max-rss"], field_name="max-rss")

    peak_pids = None
    for field_name in ("cg-pids", "max-processes"):
        if field_name in raw:
            peak_pids = _parse_int_field(raw[field_name], field_name=field_name)
            break

    exit_code = _parse_optional_int_field(raw.get("exitcode"), field_name="exitcode")
    exit_signal = _parse_optional_int_field(raw.get("exitsig"), field_name="exitsig")

    return IsolateMeta(
        status=status,
        exit_code=exit_code,
        exit_signal=exit_signal,
        wall_time_ms=wall_time_ms,
        cpu_time_ms=cpu_time_ms,
        memory_kb=memory_kb,
        peak_pids=peak_pids,
        cg_oom_killed="cg-oom-killed" in raw,
    )


def _seconds_text_to_ms(value: str | None) -> int | None:
    """Convert an isolate seconds string (e.g. '0.123') to milliseconds."""
    if value is None or value == "":
        return None
    try:
        return int(float(value) * 1000)
    except ValueError as exc:
        raise IsolateError(f"Invalid isolate time value: {value!r}") from exc


def _parse_optional_int_field(value: str | None, *, field_name: str) -> int | None:
    """Parse an optional integer field from the isolate meta file."""
    if value is None or value == "":
        return None
    return _parse_int_field(value, field_name=field_name)


def _parse_int_field(value: str, *, field_name: str) -> int:
    """Parse a required integer field from the isolate meta file."""
    try:
        return int(value)
    except ValueError as exc:
        raise IsolateError(f"Invalid isolate {field_name} value: {value!r}") from exc
