#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reading one problem template file into validated text.

A template file is plain Markdown. An override may start with one marker line,
``<!-- noca:based_on=<digest> -->``, recording the packaged default it was
written from; the marker is removed on read, so it never reaches an editor (raw
HTML would be refused there anyway).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from shared.services.problem_templates.catalogue import (
    PACKAGED_TEMPLATE_DIR,
    ProblemTemplateKey,
    normalize_template_text,
    template_policy_errors,
)

_BASED_ON_MARKER = re.compile(r"\A<!--\s*noca:based_on=(?P<digest>[0-9a-f]{16})\s*-->[ \t]*(?:\r?\n|\Z)")


class ProblemTemplateError(ValueError):
    """A problem template file is unreadable or not fit to be served."""


class ProblemTemplateReadError(ProblemTemplateError):
    """A problem template file could not be read, so its content was never judged.

    Kept apart from invalid content because the remedy differs: a read failure
    (a permission mistake, a transient I/O error) can clear without the file
    changing, so the reader must try again rather than remember the failure.
    """


@dataclass(frozen=True)
class ProblemTemplate:
    """One template's text, ready to be served.

    Attributes:
        key: Which template this is.
        text: The Markdown, without the baseline marker.
        based_on: Digest of the packaged default an override was written from,
            or ``None`` when the file records none.
    """

    key: ProblemTemplateKey
    text: str
    based_on: str | None = None


def parse_template(key: ProblemTemplateKey, raw: bytes) -> ProblemTemplate:
    """Decode and validate the bytes of one template file.

    Args:
        key: The template the file is for.
        raw: The file content.

    Returns:
        The validated template.

    Raises:
        ProblemTemplateError: If the bytes are not UTF-8, the text is empty, or
            it violates the content policy of the field it fills.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProblemTemplateError(f"not valid UTF-8: {exc.reason}") from exc
    text = text.removeprefix("﻿")
    based_on = None
    if marker := _BASED_ON_MARKER.match(text):
        based_on = marker.group("digest")
        text = text[marker.end() :]
    if not normalize_template_text(text):
        raise ProblemTemplateError("the template is empty")
    if errors := template_policy_errors(key.kind, text):
        raise ProblemTemplateError(" ".join(errors))
    return ProblemTemplate(key=key, text=text, based_on=based_on)


def load_template_file(key: ProblemTemplateKey, path: Path) -> ProblemTemplate:
    """Read and validate one template file.

    Args:
        key: The template the file is for.
        path: Where to read it from.

    Returns:
        The validated template.

    Raises:
        ProblemTemplateReadError: If the file cannot be read. Startup treats it
            like invalid content, so a permission mistake on a published file
            fails the start instead of quietly serving defaults.
        ProblemTemplateError: If the content is invalid.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProblemTemplateReadError(f"cannot read the file: {exc.strerror or exc}") from exc
    return parse_template(key, raw)


@cache
def packaged_template(key: ProblemTemplateKey) -> ProblemTemplate:
    """Return the default shipped inside the package for ``key``.

    Packaged files cannot change under a running process, so each is read once.

    Args:
        key: The template to read.

    Returns:
        The packaged default.

    Raises:
        ProblemTemplateError: If the packaged file is missing or invalid -- a
            packaging bug that the test suite and startup both catch.
    """
    return load_template_file(key, PACKAGED_TEMPLATE_DIR / key.filename)


def default_digest(key: ProblemTemplateKey) -> str:
    """Return the digest an override records in its baseline marker.

    The digest covers the normalized text, so a trailing newline or CRLF line
    endings in the packaged file do not mark every override stale.

    Args:
        key: The template whose packaged default is digested.

    Returns:
        The short SHA-256 hex digest of the packaged default.
    """
    text = normalize_template_text(packaged_template(key).text)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def baseline_marker(key: ProblemTemplateKey) -> str:
    """Return the marker line an exported override starts with."""
    return f"<!-- noca:based_on={default_digest(key)} -->"
