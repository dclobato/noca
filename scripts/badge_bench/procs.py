#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Child processes: the tree under test, alembic, and the supervised runner.

The runner child is watched once a second: its RSS is sampled from
``/proc/<pid>/status`` (so a killed run still has a peak), and it is killed on the
declared time or RSS limit. An exit is classified without guessing: ``oom`` only
when the cgroup's ``memory.events`` shows a new ``oom_kill``, otherwise a signal
death is ``killed_by_signal:<n>``.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .metrics import read_rss_kb

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_PATH = Path(__file__).resolve().parents[1]  # makes `badge_bench` importable in children


@dataclass(frozen=True)
class Tree:
    """A source tree whose ``shared`` package the runner imports.

    Attributes:
        path: Tree root (repository or worktree).
        sha: Its ``HEAD`` commit.
        dirty: Uncommitted changes under ``shared/`` or ``migrations/`` (empty when clean).
    """

    path: Path
    sha: str
    dirty: tuple[str, ...]


def git(*args: str, cwd: Path = REPO_ROOT) -> str:
    return subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def resolve_tree(ref: str | None, tree: Path | None, worktrees: Path) -> Tree:
    """Return the tree to run: an explicit path, a worktree of ``ref``, or this repository.

    A ``ref`` is resolved to its SHA and checked out (detached) once under
    ``worktrees/<sha12>``; later runs reuse it, so the reference stays runnable
    after the branch moves on.
    """
    if tree is None and ref is not None:
        sha = git("rev-parse", f"{ref}^{{commit}}")
        tree = worktrees / sha[:12]
        if not tree.exists():
            worktrees.mkdir(parents=True, exist_ok=True)
            git("worktree", "add", "--detach", str(tree), sha)
    path = (tree or REPO_ROOT).resolve()
    dirty = git("status", "--porcelain", "--", "shared", "migrations", cwd=path)
    return Tree(path, git("rev-parse", "HEAD", cwd=path), tuple(line for line in dirty.splitlines() if line))


def pythonpath(tree: Tree) -> str:
    """Return the ``PYTHONPATH`` of a child: the tree first, then the bench package."""
    return f"{tree.path}:{BENCH_PATH}"


def run_alembic(tree: Tree, env: dict[str, str], log: Path) -> float:
    """Run ``alembic upgrade head`` of ``tree`` in an isolated child; return seconds.

    Raises:
        RuntimeError: Alembic failed (its output is in ``log``).
    """
    started = time.perf_counter()
    with log.open("a", encoding="utf-8") as handle:
        result = subprocess.run(
            (sys.executable, "-m", "alembic", "upgrade", "head"), cwd=tree.path, env=env, stdout=handle, stderr=handle
        )
    if result.returncode != 0:
        raise RuntimeError(f"alembic upgrade head failed in {tree.path} (see {log})")
    return time.perf_counter() - started


def cgroup_oom_kills(
    proc_root: Path = Path("/proc/self/cgroup"), cgroup_root: Path = Path("/sys/fs/cgroup")
) -> int | None:
    """Return the ``oom_kill`` counter of this process's cgroup (v2), or None."""
    try:
        relative = next(line.split("::", 1)[1] for line in proc_root.read_text().splitlines() if line.startswith("0::"))
        for line in (cgroup_root / relative.lstrip("/") / "memory.events").read_text().splitlines():
            name, value = line.split()
            if name == "oom_kill":
                return int(value)
    except OSError, StopIteration, ValueError:
        return None
    return None


def classify(returncode: int | None, limit_hit: str | None, oom_before: int | None, oom_after: int | None) -> str:
    """Name a child's outcome from its exit and the evidence collected."""
    if limit_hit is not None:
        return limit_hit
    if returncode == 0:
        return "ok"
    if returncode is not None and returncode < 0:
        if oom_before is not None and oom_after is not None and oom_after > oom_before:
            return "oom"
        return f"killed_by_signal:{-returncode}"
    return "error"


@dataclass
class ChildResult:
    """What the supervisor observed of one child."""

    outcome: str
    returncode: int | None
    seconds: float
    peak_rss_kb: int
    samples: list[tuple[float, int]] = field(default_factory=list)


async def supervise(
    command: Sequence[str], *, cwd: Path, env: dict[str, str], stderr: Path, timeout: float, max_rss_kb: int
) -> ChildResult:
    """Run ``command``, sampling RSS every second and enforcing the declared limits."""
    oom_before = cgroup_oom_kills()
    started = time.perf_counter()
    with stderr.open("a", encoding="utf-8") as handle:
        proc = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, stdout=handle, stderr=handle)
        status_path = Path(f"/proc/{proc.pid}/status")
        peak, limit_hit = 0, None
        samples: list[tuple[float, int]] = []
        while True:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
                break
            except TimeoutError:
                pass
            elapsed = time.perf_counter() - started
            rss = read_rss_kb(status_path=status_path)
            peak = max(peak, rss)
            if len(samples) < 20_000:
                samples.append((round(elapsed, 1), rss))
            if elapsed > timeout or rss > max_rss_kb:
                limit_hit = "timeout" if elapsed > timeout else "rss_limit"
                proc.kill()
                await proc.wait()
                break
    outcome = classify(proc.returncode, limit_hit, oom_before, cgroup_oom_kills())
    return ChildResult(outcome, proc.returncode, round(time.perf_counter() - started, 3), peak, samples)
