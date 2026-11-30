#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The edit-journal fence that keeps readers off unresolved publications.

An editor Save promotes a problem's whole test-case directory before its
transaction commits, and journals that promotion until the directory is final. A
reader -- the judge's test-case snapshot, or Arena's expected-output diff -- reads a
problem only when no journal says its directory may still hold files that no
committed row describes. Every doubt fails closed: a journal or journal directory
that cannot be read blocks the read rather than letting it through.

It lives in ``shared`` because both the autojudge and Arena consult it.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from shared.services.problem_package.journal import read_journal
from shared.services.problem_package.journal_model import JOURNAL_SUFFIX, JournalKind, PromotionState

logger = logging.getLogger(__name__)


def _named_problem(path: Path) -> str | None:
    """Return the ``problem_id`` an unreadable journal still names, if any."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    problem_id = payload.get("problem_id") if isinstance(payload, dict) else None
    return problem_id if isinstance(problem_id, str) else None


def _listed_journals(journal_root: Path) -> list[Path] | None:
    """List the journal files under ``journal_root``, letting real errors through.

    ``Path.glob`` and ``Path.is_dir`` report an unreadable directory as an empty or
    missing one, which would silently open the fence. Only a directory that is
    confirmed absent counts as "no journals".

    Returns:
        The journal paths, sorted, or ``None`` when the directory does not exist.

    Raises:
        OSError: If the directory exists but cannot be listed.
    """
    try:
        with os.scandir(journal_root) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.name.endswith(JOURNAL_SUFFIX))
    except FileNotFoundError:
        return None


def _vanished(path: Path) -> bool:
    """Report whether ``path`` is confirmed gone; any other ``stat`` failure is not proof."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def unresolved_publication(journal_root: Path, problem_id: str) -> Path | None:
    """Return the edit journal that keeps ``problem_id`` from being read, if any.

    An editor Save promotes its directory **before** it commits, and a failed or
    crashed Save puts the old directory back only after its row lock is gone. The
    journal is on disk for that whole window, so it is the fence:

    - an edit journal in any state but ``COMMITTED`` means the directory may hold
      files no committed row describes;
    - a ``COMMITTED`` journal only awaits quarantine cleanup;
    - an import journal is ignored: the caller holds a lock on the problem row, and
      an import's row is visible only once the import committed;
    - a journal that cannot be read fails closed. It blocks the problem it still
      names, or every problem of the domain when it names none, until an operator
      repairs or removes it. Only a journal confirmed gone since the listing counts
      as cleared;
    - a journal directory that exists but cannot be listed fails closed for every
      problem of the domain, because nothing proves it holds no journal.

    Args:
        journal_root: The domain's journal directory.
        problem_id: The problem about to be read.

    Returns:
        The blocking journal's path (the directory itself when it cannot be
        listed), or ``None`` when the directory is committed.
    """
    try:
        journals = _listed_journals(journal_root)
    except OSError as exc:
        logger.error(
            "Edit journal directory %s cannot be listed (%s); judging of its domain is blocked until it is readable",
            journal_root,
            exc,
        )
        return journal_root
    for path in journals or ():
        journal = read_journal(path)
        if journal is None:
            if _vanished(path):
                continue
            named = _named_problem(path)
            if named is None or named == problem_id:
                logger.error(
                    "Unreadable edit journal %s blocks judging of %s until an operator repairs or removes it",
                    path,
                    "every problem of its domain" if named is None else f"problem {problem_id}",
                )
                return path
            continue
        if journal.problem_id != problem_id or journal.kind is not JournalKind.EDIT:
            continue
        if journal.state is not PromotionState.COMMITTED:
            return path
    return None
