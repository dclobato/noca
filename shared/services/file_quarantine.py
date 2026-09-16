#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rollback-safe quarantine for files removed with database records."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path


class FileQuarantineFinalizationError(RuntimeError):
    """Raised when committed removal leaves a quarantine directory behind."""


@dataclass(slots=True)
class FileQuarantine:
    """Track artifact moves so a failed transaction can restore them."""

    moves: list[tuple[Path, Path]] = field(default_factory=list)
    directories: list[Path] = field(default_factory=list)

    def move(self, source: Path, quarantine_directory: Path) -> None:
        """Move one existing artifact into its guarded quarantine."""
        if not source.exists():
            return
        quarantine_directory.mkdir(parents=True, exist_ok=True)
        if quarantine_directory not in self.directories:
            self.directories.append(quarantine_directory)
        destination = quarantine_directory / source.name
        source.replace(destination)
        self.moves.append((source, destination))

    def restore(self) -> None:
        """Restore every quarantined artifact in reverse move order."""
        for source, destination in reversed(self.moves):
            if destination.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                destination.replace(source)
        for directory in reversed(self.directories):
            shutil.rmtree(directory, ignore_errors=True)
        self.moves.clear()
        self.directories.clear()

    def discard(self) -> None:
        """Erase quarantined artifacts after the database commit."""
        failed: list[Path] = []
        for directory in reversed(self.directories):
            try:
                shutil.rmtree(directory)
            except OSError:
                failed.append(directory)
        if failed:
            paths = ", ".join(str(path) for path in failed)
            raise FileQuarantineFinalizationError(f"Committed removal left quarantine data at: {paths}")
        self.moves.clear()
        self.directories.clear()
