#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fixtures for the similarity engine tests.

Nothing here touches PostgreSQL or Valkey: the engine has neither, and its
tests must run where neither exists.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from similarity.engine import SourceRecord

_REPO_ROOT = Path(__file__).resolve().parents[2]

_LAUNCHER = """\
#!{python}
import sys
from pathlib import Path

sys.path.insert(0, {root!r})
from tests.similarity.fake_dolos import main

raise SystemExit(main(Path({scenario!r}), sys.argv[1:]))
"""


class FakeDolos:
    """Handle on a fake ``dolos`` executable living in a temporary directory."""

    def __init__(self, directory: Path) -> None:
        """Create the launcher and an empty scenario.

        Args:
            directory: A private directory for the launcher and its files.
        """
        self._scenario = directory / "scenario.json"
        self._calls = directory / "calls.jsonl"
        self._orphan = directory / "orphan.pid"
        launcher = directory / "dolos"
        launcher.write_text(
            _LAUNCHER.format(python=sys.executable, root=str(_REPO_ROOT), scenario=str(self._scenario)),
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        self.executable = str(launcher)
        self.configure()

    def configure(self, **scenario: Any) -> None:
        """Replace the scenario the next invocations follow.

        Args:
            **scenario: Keys understood by ``tests.similarity.fake_dolos.main``.
        """
        self._scenario.write_text(json.dumps(scenario), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        """Return every ``run`` invocation recorded so far, oldest first."""
        if not self._calls.exists():
            return []
        return [json.loads(line) for line in self._calls.read_text(encoding="utf-8").splitlines()]

    def orphan_pid(self) -> int | None:
        """Return the pid of the child an ``orphan`` scenario left behind, once it exists."""
        text = self._orphan.read_text(encoding="utf-8") if self._orphan.exists() else ""
        return int(text) if text else None


@pytest.fixture
def fake_dolos(tmp_path: Path) -> FakeDolos:
    """Provide a fake Dolos executable with a default, well-behaved scenario."""
    directory = tmp_path / "fake-dolos"
    directory.mkdir()
    return FakeDolos(directory)


def record(
    submission: str,
    participant: str,
    source: str,
    *,
    problem: str = "p1",
    language: str = "python3",
    grouper: str = "g1",
) -> SourceRecord:
    """Build a record with short positional identifiers.

    Args:
        submission: Submission identifier.
        participant: Participant identifier.
        source: Source text; with the fake, its words are its fingerprints.
        problem: Problem identifier.
        language: NOCA language key.
        grouper: Grouper identifier.

    Returns:
        The record.
    """
    return SourceRecord(
        grouper_id=grouper,
        participant_id=participant,
        problem_id=problem,
        language_id=language,
        submission_id=submission,
        source_code=source,
    )
