#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The similarity reading touches no database, engine or application."""

from __future__ import annotations

import ast
import dataclasses
import subprocess
import sys
from pathlib import Path

import pytest

from shared.services.similarity_reading import PairScoreInput
from similarity.engine import PairScore

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "shared" / "services" / "similarity_reading"
MODULES = sorted(PACKAGE.glob("*.py"))
FORBIDDEN = ("arena", "web", "similarity", "autojudge", "rating", "sqlalchemy", "asyncpg", "valkey", "redis")


def test_package_has_the_planned_modules() -> None:
    """The scan below would pass vacuously on an empty directory."""
    assert {path.stem for path in MODULES} >= {"aggregation", "groups", "parameters", "projection", "reading", "types"}


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.name)
def test_module_imports_only_the_standard_library_and_its_own_package(path: Path) -> None:
    """Every import is relative to the package or names a standard-library module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                assert node.level == 1, f"{path.name} imports from outside the package"
                continue
            names = [node.module or ""]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            assert name.split(".")[0] in sys.stdlib_module_names, f"{path.name} imports {name}"


def test_reading_in_a_fresh_interpreter_loads_no_database_engine_or_application() -> None:
    """A complete reading runs without any driver, engine or application module."""
    script = (
        "import sys\n"
        "from shared.services.similarity_reading import (\n"
        "    PairScoreInput, Participant, Problem, read_similarity)\n"
        "reading = read_similarity(\n"
        "    participants=[Participant('a'), Participant('b')],\n"
        "    problems=[Problem('p1'), Problem('p2')],\n"
        "    scores=[PairScoreInput('p1', 'a', 'b', 1.0, 's1', 's2'),\n"
        "            PairScoreInput('p2', 'a', 'b', 1.0, 's3', 's4')])\n"
        "assert len(reading.groups) == 1\n"
        f"forbidden = {FORBIDDEN!r}\n"
        "print(','.join(sorted(name for name in sys.modules if name.split('.')[0] in forbidden)))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=60
    )

    assert completed.stdout.strip() == ""


def test_score_input_is_aligned_with_the_engine_contract() -> None:
    """The input is the engine's ``PairScore`` without grouper and language."""
    engine_fields = [field.name for field in dataclasses.fields(PairScore)]
    reading_fields = [field.name for field in dataclasses.fields(PairScoreInput)]

    assert reading_fields == [name for name in engine_fields if name not in {"grouper_id", "language_id"}]
