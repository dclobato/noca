#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The engine stays independent of every application module and data store.

The package has three parts with three import rules:

* the neutral part (engine, source protocol, probe, the loop and its cooldown)
  imports the standard library and ``similarity`` only, and never the Arena
  source;
* the Arena source may also import ``shared`` and SQLAlchemy;
* the worker shell (configuration, database, registry, healthcheck, process)
  wires those together and may also import ``shared``, SQLAlchemy, pydantic and
  watchfiles, but never an application package.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from similarity.sources import PendingGrouper, SimilaritySource

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "similarity"
ARENA_SOURCE = PACKAGE / "arena_source"
WORKER_SHELL_FILES = ("config.py", "database.py", "healthcheck.py", "registry.py", "worker.py")
WORKER_SHELL_MODULES = sorted(PACKAGE / name for name in WORKER_SHELL_FILES)
NEUTRAL_MODULES = sorted(
    path for path in PACKAGE.rglob("*.py") if ARENA_SOURCE not in path.parents and path not in set(WORKER_SHELL_MODULES)
)
ARENA_SOURCE_MODULES = sorted(ARENA_SOURCE.rglob("*.py"))
FORBIDDEN = ("arena", "web", "shared", "autojudge", "rating", "sqlalchemy", "asyncpg", "valkey", "redis")
DOMAIN_WORDS = ("student", "teacher", "classroom", "enrol", "problem_set", "contest", "team", "aluno", "turma", "lista")


def test_importing_the_package_loads_no_application_module_or_driver() -> None:
    """A fresh interpreter that imports the whole package has none of them loaded."""
    script = (
        "import sys\n"
        "import similarity.engine, similarity.sources, similarity.probe, similarity.loop, similarity.cooldown\n"
        f"forbidden = {FORBIDDEN!r}\n"
        "loaded = sorted(name for name in sys.modules if name.split('.')[0] in forbidden)\n"
        "print(','.join(loaded))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=60
    )

    assert completed.stdout.strip() == ""


def _imports(path: Path) -> set[str]:
    """Return the dotted names a module imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
    return imported


@pytest.mark.parametrize("path", NEUTRAL_MODULES, ids=lambda path: str(path.relative_to(PACKAGE)))
def test_no_neutral_module_imports_outside_the_package_and_the_standard_library(path: Path) -> None:
    """Every import is the standard library or the neutral part of ``similarity``."""
    imported = _imports(path)

    assert {name.split(".")[0] for name in imported} <= set(sys.stdlib_module_names) | {"similarity"}
    assert not any(name.startswith("similarity.arena_source") for name in imported)


@pytest.mark.parametrize("path", ARENA_SOURCE_MODULES, ids=lambda path: str(path.relative_to(PACKAGE)))
def test_the_arena_source_imports_only_shared_and_sqlalchemy(path: Path) -> None:
    """The worker reads the shared schema; it never imports an application."""
    roots = {name.split(".")[0] for name in _imports(path)}

    assert roots <= set(sys.stdlib_module_names) | {"similarity", "shared", "sqlalchemy"}


@pytest.mark.parametrize("path", WORKER_SHELL_MODULES, ids=lambda path: path.name)
def test_the_worker_shell_imports_no_application_package(path: Path) -> None:
    """The shell wires shared services and libraries together; it imports no application."""
    roots = {name.split(".")[0] for name in _imports(path)}
    allowed = {"similarity", "shared", "sqlalchemy", "pydantic", "pydantic_settings", "watchfiles"}

    assert roots <= set(sys.stdlib_module_names) | allowed


def test_the_loop_catches_the_neutral_publication_error() -> None:
    """The loop depends on the contract's error class, not on the Arena source."""
    imported = _imports(PACKAGE / "loop.py")

    assert "similarity.sources" in imported
    assert not any(name.startswith("similarity.arena_source") for name in imported)


def test_importing_the_arena_source_loads_no_application_module() -> None:
    """A fresh interpreter that imports the Arena source has no application loaded."""
    script = (
        "import sys\n"
        "import similarity.arena_source\n"
        "applications = ('arena', 'web', 'autojudge', 'rating')\n"
        "loaded = sorted(name for name in sys.modules if name.split('.')[0] in applications)\n"
        "print(','.join(loaded))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=60
    )

    assert completed.stdout.strip() == ""


@pytest.mark.parametrize("path", NEUTRAL_MODULES, ids=lambda path: str(path.relative_to(PACKAGE)))
def test_identifiers_use_neutral_vocabulary(path: Path) -> None:
    """Names speak of groupers and participants, never of a domain's entities."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names |= {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    names |= {
        node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }

    offenders = sorted(name for name in names if any(word in name.lower() for word in DOMAIN_WORDS))

    assert offenders == []


def test_a_source_is_recognised_by_its_shape_alone() -> None:
    """Anything with the four operations is a source; nothing has to inherit."""

    class InMemorySource:
        name = "memory"

        async def select_pending(self, limit: int) -> list[PendingGrouper]:
            return [PendingGrouper(grouper_id="g1", generation="1")][:limit]

        async def load(self, pending: PendingGrouper) -> list[object]:
            return []

        async def publish_result(self, pending: PendingGrouper, result: object) -> bool:
            return True

        async def publish_failure(self, pending: PendingGrouper, error: Exception) -> bool:
            return True

    assert isinstance(InMemorySource(), SimilaritySource)
    assert not isinstance(object(), SimilaritySource)
