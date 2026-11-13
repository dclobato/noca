#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem templates published by the operator, read without a deployment.

The operator writes ``<root>/<kind>.<language>.md`` and Web and Arena both pick
it up -- one tree serves both modules, because an authoring convention does not
depend on where the problem is created. The semantics follow the email template
overrides (:mod:`shared.services.email_templates.overrides`):

*Startup fails closed, runtime fails soft.* Every file is validated before the
process serves traffic. Afterwards a file that changes into something invalid is
logged and the last valid version (or the packaged default) keeps being served,
so an editing mistake never takes the editor down.

*The retained version is per process,* so replicas can disagree until a broken
file is fixed. Publish by writing a sibling file and renaming it into place.
"""

from __future__ import annotations

import logging
from pathlib import Path

from shared.services.override_files import FileSignature, OverrideProblem, OverrideState, message_without_host_path
from shared.services.problem_templates.catalogue import (
    ALL_TEMPLATE_KEYS,
    ProblemTemplateKey,
)
from shared.services.problem_templates.loader import (
    ProblemTemplate,
    ProblemTemplateError,
    ProblemTemplateReadError,
    default_digest,
    load_template_file,
)

logger = logging.getLogger(__name__)


class FilesystemProblemTemplateSource:
    """Serve problem template overrides from one directory, cached by stat.

    The source is consulted whenever an editor page is built, so it stats one
    file per template and reparses only when mtime, size, or inode changed.
    """

    def __init__(self, root: Path) -> None:
        """Bind the source to an override directory.

        Args:
            root: Directory holding ``<kind>.<language>.md`` files.
        """
        self._root = root
        self._signatures: dict[ProblemTemplateKey, FileSignature] = {}
        self._templates: dict[ProblemTemplateKey, ProblemTemplate] = {}
        self._errors: dict[ProblemTemplateKey, str] = {}

    @property
    def root(self) -> Path:
        """Expose the directory this source reads."""
        return self._root

    def path_for(self, key: ProblemTemplateKey) -> Path:
        """Return the file an override for ``key`` is read from."""
        return self._root / key.filename

    def get(self, key: ProblemTemplateKey) -> ProblemTemplate | None:
        """Return the current override for ``key``, or ``None`` for the packaged default.

        A file that disappeared drops back to the default; a file that changed
        is reread and validated before it replaces the retained version.

        Args:
            key: The template being served.

        Returns:
            The override to serve, or ``None``.
        """
        path = self.path_for(key)
        try:
            signature = FileSignature.of(path)
        except OSError as exc:
            return self._retain_through(key, path, exc)
        if signature is None:
            self._forget(key)
            return None
        if self._signatures.get(key) == signature:
            return self._templates.get(key)
        self._signatures[key] = signature
        self._adopt(key, path)
        return self._templates.get(key)

    def _retain_through(self, key: ProblemTemplateKey, path: Path, exc: OSError) -> ProblemTemplate | None:
        """Keep serving what works when the file cannot be examined.

        The signature is dropped so the file is reread once it is readable again.
        """
        self._signatures.pop(key, None)
        self._errors[key] = message_without_host_path(exc, path)
        logger.error(
            "problem template override unreadable: key=%s path=%s reason=%s action=%s",
            key,
            path,
            exc,
            self._fallback(key),
        )
        return self._templates.get(key)

    def _adopt(self, key: ProblemTemplateKey, path: Path) -> None:
        """Read and validate a changed file, retaining the last valid version."""
        try:
            template = load_template_file(key, path)
        except ProblemTemplateError as exc:
            # Deliberately not raised: the retained version (or the packaged
            # default) keeps being served until the file is fixed.
            if isinstance(exc, ProblemTemplateReadError):
                # Not a verdict on the content. A permission fix leaves mtime,
                # size and inode unchanged, so a remembered signature would keep
                # the failure forever; forget it and read again next time.
                self._signatures.pop(key, None)
            self._errors[key] = message_without_host_path(exc, path)
            logger.error(
                "problem template override rejected: key=%s path=%s reason=%s action=%s",
                key,
                path,
                exc,
                self._fallback(key),
            )
            return
        self._errors.pop(key, None)
        self._templates[key] = template
        if template.based_on is not None and template.based_on != default_digest(key):
            logger.warning(
                "problem template override is stale: key=%s based_on=%s current=%s",
                key,
                template.based_on,
                default_digest(key),
            )
        logger.info("problem template override loaded: key=%s path=%s", key, path)

    def _fallback(self, key: ProblemTemplateKey) -> str:
        """Name what keeps being served for ``key`` after a failed read."""
        return "retaining last valid override" if key in self._templates else "using packaged default"

    def _forget(self, key: ProblemTemplateKey) -> None:
        """Drop every trace of a template whose file is gone."""
        self._signatures.pop(key, None)
        self._templates.pop(key, None)
        self._errors.pop(key, None)

    def describe(self) -> tuple[OverrideState, ...]:
        """Report per-template source and validation state for operator visibility."""
        states = []
        for key in ALL_TEMPLATE_KEYS:
            template = self._templates.get(key)
            based_on = None if template is None else template.based_on
            states.append(
                OverrideState(
                    key=str(key),
                    path=self.path_for(key),
                    active=template is not None,
                    error=self._errors.get(key),
                    based_on=based_on,
                    stale=based_on is not None and based_on != default_digest(key),
                )
            )
        return tuple(states)


def validate_override_tree(root: Path) -> tuple[OverrideProblem, ...]:
    """Validate every entry of an override directory.

    Every entry is judged, not only the ones that look like templates: a
    ``statement.en.txt``, a directory named ``statement.en.md`` or a broken link
    is an override the operator meant to publish and that would never be
    served, so it refuses the start like an invalid file. Hidden entries (a
    leading ``.``) are skipped: the directory is meant to live in Git, and
    ``--export`` writes a hidden temporary file before renaming it into place.

    Args:
        root: The override directory.

    Returns:
        Every problem found, in filename order. An empty tuple means the tree is
        fit to start from. A directory that cannot be listed is a problem: it is
        indistinguishable from an empty one at every later point, so it must
        refuse the start rather than quietly serve packaged defaults.
    """
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        return (OverrideProblem(path=root, reason=f"cannot read override directory: {exc}"),)
    problems: list[OverrideProblem] = []
    for path in entries:
        if path.name.startswith("."):
            continue
        key = ProblemTemplateKey.from_filename(path.name)
        if key is None:
            problems.append(OverrideProblem(path=path, reason="not a problem template name (<kind>.<language>.md)"))
            continue
        # ``is_file`` follows links, so a link to a file passes while a directory,
        # a broken link or any other non-regular entry does not.
        if not path.is_file():
            problems.append(OverrideProblem(path=path, reason="not a regular file (or a link to one)"))
            continue
        try:
            load_template_file(key, path)
        except ProblemTemplateError as exc:
            problems.append(OverrideProblem(path=path, reason=str(exc)))
    return tuple(problems)
