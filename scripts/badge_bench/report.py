#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Describe where a measurement was taken: hardware, limits, versions, PostgreSQL settings.

Nothing here reads a credential. The admin target is recorded as ``user@host:port``
and command lines are recorded only after the safety check refused any DSN with a
password.
"""

from __future__ import annotations

import json
import os
import platform
import resource
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

_PG_SETTINGS = (
    "shared_buffers",
    "work_mem",
    "maintenance_work_mem",
    "effective_cache_size",
    "max_parallel_workers_per_gather",
    "jit",
    "random_page_cost",
    "synchronous_commit",
    "max_connections",
)


def _first_line(path: Path, prefix: str) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return None


def _cgroup_memory_max() -> str | None:
    try:
        relative = next(
            line.split("::", 1)[1]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        return (Path("/sys/fs/cgroup") / relative.lstrip("/") / "memory.max").read_text().strip()
    except OSError, StopIteration:
        return None


def host_info() -> dict[str, Any]:
    """Return CPU, memory, cgroup and rlimit facts of this machine."""
    limits = {}
    for name in ("RLIMIT_AS", "RLIMIT_DATA", "RLIMIT_NOFILE"):
        soft, hard = resource.getrlimit(getattr(resource, name))
        limits[name] = [soft, hard]
    return {
        "cpu_model": _first_line(Path("/proc/cpuinfo"), "model name"),
        "cpu_count": os.cpu_count(),
        "mem_total": _first_line(Path("/proc/meminfo"), "MemTotal"),
        "cgroup_memory_max": _cgroup_memory_max(),
        "rlimits": limits,
        "platform": platform.platform(),
    }


def versions() -> dict[str, str]:
    """Return the Python and library versions the runner uses (the current venv)."""
    found = {"python": sys.version.split()[0]}
    for package in ("sqlalchemy", "asyncpg", "pytz"):
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            found[package] = "missing"
    return found


async def contention(conn: Any, database: str) -> dict[str, Any]:
    """Return what else loads the host and the server, around a measured pass.

    A run's time is only attributable to the code when nothing else competed for
    the machine; recording the load average and the server's other active
    backends lets a slow run be told apart from a busy host (#322).

    Args:
        conn: An admin connection to the server.
        database: The clone the pass runs on, whose own backends are excluded.

    Returns:
        The 1-, 5- and 15-minute load averages and the other active backends,
        counted per database and including autovacuum workers.
    """
    rows = await conn.fetch(
        "SELECT coalesce(datname, '') AS datname, count(*) AS active FROM pg_stat_activity "
        "WHERE state = 'active' AND pid <> pg_backend_pid() AND coalesce(datname, '') <> $1 "
        "GROUP BY 1 ORDER BY 1",
        database,
    )
    return {
        "loadavg": [round(value, 2) for value in os.getloadavg()],
        "other_active_backends": {row["datname"]: row["active"] for row in rows},
    }


async def postgres_info(conn: Any) -> dict[str, Any]:
    """Return the server version and the settings that shape query cost.

    Each value is the server's own display form (``SHOW``), for example
    ``128MB``. Joining ``pg_settings.setting`` to its unit would misread a
    multiple unit: 16,384 pages of ``8kB`` would read as ``163848kB`` (#322).
    """
    settings = {
        row["name"]: row["value"]
        for row in await conn.fetch(
            "SELECT name, current_setting(name) AS value FROM pg_settings WHERE name = ANY($1::text[])",
            list(_PG_SETTINGS),
        )
    }
    return {"version": await conn.fetchval("SHOW server_version"), "settings": settings}


def phases(result: dict[str, Any] | None) -> dict[str, float] | None:
    """Split a full pass into its staging and page phases, from the runner's stages (#322).

    The boundary is ``build_pass_population`` returning: staging is that call,
    which stages the population inputs and runs every population statement; the
    page phase is the rest of ``reconcile_full_pass``, the first page's history
    read included. A tree without the marker (the #321 reference) has no split.

    An ``owned`` run (#323) is split by its transactions instead: staging is the
    staging transactions, restages included, and pages are the page
    transactions, rolled-back attempts and the final empty page included;
    ``full_pass`` is its ``pass_total``, which also counts the lock, claim,
    completion and release.

    Args:
        result: The runner's ``result`` line, or ``None`` for a failed run.

    Returns:
        ``{"staging", "pages", "full_pass"}`` in seconds, or ``None`` without the marker,
        plus ``range_staging`` -- the bounded reads' interval staging, a part of
        ``staging`` -- when the tree has it.
    """
    stages = (result or {}).get("stages") or {}
    if (result or {}).get("mode") == "owned":
        return _owned_phases(result or {}, stages)
    passes = [path for path in stages if path.endswith("reconcile_full_pass")]
    if len(passes) != 1:
        return None
    marker = stages.get(f"{passes[0]} > build_pass_population")
    if marker is None:
        return None
    full = stages[passes[0]]["seconds"]
    staging = marker["seconds"]
    split = {"staging": round(staging, 4), "pages": round(full - staging, 4), "full_pass": round(full, 4)}
    inside = f"{passes[0]} > build_pass_population > "
    ranges = [entry for path, entry in stages.items() if path.startswith(inside) and path.endswith("stage_read_ranges")]
    if ranges:
        split["range_staging"] = round(sum(entry["seconds"] for entry in ranges), 4)
    return split


def _owned_phases(result: dict[str, Any], stages: dict[str, Any]) -> dict[str, float]:
    seconds = result.get("seconds") or {}
    split = {
        "staging": seconds.get("staging", 0.0),
        "pages": seconds.get("pages", 0.0),
        "full_pass": seconds.get("pass_total", 0.0),
    }
    ranges = [
        entry
        for path, entry in stages.items()
        if "build_pass_population > " in path and path.endswith("stage_read_ranges")
    ]
    if ranges:
        split["range_staging"] = round(sum(entry["seconds"] for entry in ranges), 4)
    return split


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write a report with stable formatting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


def read_side_file(path: Path) -> dict[str, Any]:
    """Fold a runner side file into ``{"meta", "stages", "sql_errors", "transactions", "result", "error"}``.

    A partial file (killed run) still yields its stages, statement failures and,
    for an ``owned`` run, the transactions that ended.
    """
    folded: dict[str, Any] = {
        "meta": None,
        "stages": [],
        "sql_errors": [],
        "transactions": [],
        "result": None,
        "error": None,
    }
    if not path.exists():
        return folded
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # a line cut by a kill
        kind = entry.pop("type", None)
        if kind == "stage":
            folded["stages"].append(entry)
        elif kind == "sql_error":
            folded["sql_errors"].append(entry)
        elif kind == "transaction":
            folded["transactions"].append(entry)
        elif kind in ("meta", "result", "error"):
            folded[kind] = entry
    return folded
