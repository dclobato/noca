#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The fixed set of problem authoring templates and how each one is named.

Three documents exist in every statement language: the authoring guidelines
shown before a problem is created, and the statement and editorial starters
loaded into a new problem's editor. A template is addressed by kind and
language, and stored as ``<kind>.<language>.md`` both in the package and in an
operator's override directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from shared.enumerations import StatementLanguage
from shared.problem_statement_markdown import validate_editorial_content, validate_md_content

TEMPLATE_SUFFIX = ".md"
PACKAGED_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "problem_template"
DEFAULT_TEMPLATE_LANGUAGE = StatementLanguage.EN


class ProblemTemplateKind(StrEnum):
    """Which authoring document a template is."""

    GUIDELINES = "guidelines"
    STATEMENT = "statement"
    EDITORIAL = "editorial"


@dataclass(frozen=True, order=True)
class ProblemTemplateKey:
    """One template: a kind in one statement language."""

    kind: ProblemTemplateKind
    language: StatementLanguage

    @property
    def filename(self) -> str:
        """Return the file name the template is stored under."""
        return f"{self.kind.value}.{self.language.value}{TEMPLATE_SUFFIX}"

    def __str__(self) -> str:
        """Render the key as its file stem, e.g. ``statement.en``."""
        return f"{self.kind.value}.{self.language.value}"

    @classmethod
    def from_filename(cls, filename: str) -> ProblemTemplateKey | None:
        """Parse a file name back into a key.

        Args:
            filename: A bare file name such as ``editorial.pt.md``.

        Returns:
            The key, or ``None`` when the name is not a catalogue file.
        """
        if not filename.endswith(TEMPLATE_SUFFIX):
            return None
        kind, _, language = filename.removesuffix(TEMPLATE_SUFFIX).partition(".")
        try:
            return cls(ProblemTemplateKind(kind), StatementLanguage(language))
        except ValueError:
            return None


ALL_TEMPLATE_KEYS: tuple[ProblemTemplateKey, ...] = tuple(
    ProblemTemplateKey(kind, language) for kind in ProblemTemplateKind for language in StatementLanguage
)


def resolve_template_language(raw: str | None) -> StatementLanguage:
    """Return the template language for a requested code, defaulting to English.

    Arena's "Detect automatically" choice is an empty value, and Contest problems
    carry no language at all; both get the default.

    Args:
        raw: A statement-language code, empty, or ``None``.

    Returns:
        The matching language, or :data:`DEFAULT_TEMPLATE_LANGUAGE`.
    """
    try:
        return StatementLanguage((raw or "").strip().lower())
    except ValueError:
        return DEFAULT_TEMPLATE_LANGUAGE


def normalize_template_text(text: str) -> str:
    """Return the form two texts are compared in to decide they are the same template.

    Browsers submit textarea content with CRLF line endings and editors add or
    drop a trailing newline, none of which means the author changed anything.

    Args:
        text: Markdown text as stored, submitted, or read from a file.

    Returns:
        The text with LF line endings and no surrounding whitespace.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def template_policy_errors(kind: ProblemTemplateKind, text: str) -> list[str]:
    """Check a template against the content policy of the field it fills.

    A statement template must be something the statement field accepts, or an
    author would be handed a starter that cannot be saved once edited. The
    guidelines are only displayed, and follow the editorial policy so they may
    link to external references.

    Args:
        kind: Which document the text is.
        text: Template Markdown, without any baseline marker.

    Returns:
        Policy violations; empty when the text is acceptable.
    """
    if kind is ProblemTemplateKind.STATEMENT:
        return validate_md_content(text)
    return validate_editorial_content(text)
