#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Building blocks shared by the host-managed override directories.

Email templates and problem authoring templates both let an operator publish
files into a directory that a running process rereads without a deployment.
What the two share is the bookkeeping, not the file format: detecting a change
from ``stat`` alone, telling "gone" apart from "unreadable", keeping host paths
out of administrator-facing messages, and the state each one reports.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileSignature:
    """The stat fields a change is detected from, without reading the file."""

    mtime_ns: int
    size: int
    inode: int

    @classmethod
    def of(cls, path: Path) -> FileSignature | None:
        """Return the signature of ``path``, or ``None`` when it does not exist.

        Only an absent file returns ``None``. Every other stat failure -- a
        permission change, an I/O error, a directory that became a file -- is
        raised, because "gone" and "unreadable" mean opposite things here: the
        first is how an operator reverts to the packaged default, and the second
        must leave what is already being served alone.

        Raises:
            OSError: If the path exists but cannot be stat-ed.
        """
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return cls(mtime_ns=stat.st_mtime_ns, size=stat.st_size, inode=stat.st_ino)


@dataclass(frozen=True)
class OverrideState:
    """What one catalogue key is currently served from, and why.

    Attributes:
        key: The catalogue key this state describes.
        path: Where the override for the key would be read from.
        active: Whether a valid override is in use instead of the packaged default.
        error: The validation error retained from the last failed read, if any.
        based_on: Digest of the packaged default recorded by the active override,
            or ``None`` when it has no baseline metadata.
        stale: Whether ``based_on`` names a digest the packaged default no longer has.
    """

    key: str
    path: Path
    active: bool
    error: str | None = None
    based_on: str | None = None
    stale: bool = False


@dataclass(frozen=True)
class OverrideProblem:
    """One reason a tree is not fit to start from."""

    path: Path
    reason: str

    def __str__(self) -> str:
        """Render the problem as ``filename: reason`` for logs and the CLI."""
        return f"{self.path.name}: {self.reason}"


def message_without_host_path(exc: Exception, path: Path) -> str:
    """Return an error message naming the file rather than its place on the host.

    The retained message is shown to administrators on the visibility pages,
    where the container's directory layout is noise at best. Logs keep the full
    path: that reader is on the host and needs it.

    Args:
        exc: The error whose message is shown.
        path: The override file the error is about.

    Returns:
        The message with every absolute spelling of the path replaced by its name.
    """
    message = str(exc)
    for absolute in (str(path), getattr(exc, "filename", None)):
        if absolute:
            message = message.replace(str(absolute), path.name)
    return message
