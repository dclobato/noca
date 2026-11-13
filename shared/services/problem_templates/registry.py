#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The effective problem templates of one process, and the startup check.

Web and Arena each hold one registry, built from their own settings, because
shared code must not import module configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from shared.enumerations import StatementLanguage
from shared.services.problem_templates.catalogue import (
    ALL_TEMPLATE_KEYS,
    ProblemTemplateKey,
    ProblemTemplateKind,
    normalize_template_text,
    resolve_template_language,
)
from shared.services.problem_templates.loader import ProblemTemplateError, packaged_template
from shared.services.problem_templates.overrides import FilesystemProblemTemplateSource, validate_override_tree

TemplateSource = Literal["default", "override"]
BaselineStatus = Literal["not_applicable", "not_recorded", "matches", "stale"]


@dataclass(frozen=True)
class ProblemTemplateView:
    """One effective template and where this process is serving it from.

    Attributes:
        key: The template.
        text: The Markdown being served.
        source: Packaged default or operator override.
        baseline_status: How an active override's baseline marker relates to the
            current packaged default.
        error: A runtime override error retained by this process, if any.
    """

    key: ProblemTemplateKey
    text: str
    source: TemplateSource
    baseline_status: BaselineStatus
    error: str | None


class ProblemTemplateRegistry:
    """Serve each template from its override when one is valid, else the packaged default."""

    def __init__(self, override_source: FilesystemProblemTemplateSource | None = None) -> None:
        """Build the registry and read every packaged default once.

        Args:
            override_source: The operator's override directory, or ``None`` when
                overrides are disabled.

        Raises:
            ProblemTemplateError: If a packaged default is missing or invalid.
        """
        self._overrides = override_source
        for key in ALL_TEMPLATE_KEYS:
            packaged_template(key)

    @property
    def override_source(self) -> FilesystemProblemTemplateSource | None:
        """Expose the override backend, if any."""
        return self._overrides

    def text(self, kind: ProblemTemplateKind, language: str | StatementLanguage | None = None) -> str:
        """Return the effective template text for a kind and a requested language.

        Args:
            kind: Which document.
            language: A statement-language code; empty or unknown means English.

        Returns:
            The Markdown to serve.
        """
        key = ProblemTemplateKey(kind, resolve_template_language(language))
        override = None if self._overrides is None else self._overrides.get(key)
        return (override or packaged_template(key)).text

    def texts_by_language(self, kind: ProblemTemplateKind) -> dict[str, str]:
        """Return the effective text of one kind in every language, keyed by code."""
        return {language.value: self.text(kind, language) for language in StatementLanguage}

    def is_boilerplate(self, kind: ProblemTemplateKind, text: str | None) -> bool:
        """Tell whether ``text`` is a template the author never edited.

        The comparison covers every language, and the packaged defaults as well
        as the effective texts, so a starter inserted before an override was
        published is still recognized.

        Args:
            kind: Which document the text fills.
            text: The submitted Markdown.

        Returns:
            True when the normalized text equals one of the templates.
        """
        candidate = normalize_template_text(text or "")
        if not candidate:
            return False
        for language in StatementLanguage:
            key = ProblemTemplateKey(kind, language)
            if candidate in {
                normalize_template_text(self.text(kind, language)),
                normalize_template_text(packaged_template(key).text),
            }:
                return True
        return False

    def describe(self) -> tuple[ProblemTemplateView, ...]:
        """Report every template's effective text and source, in catalogue order."""
        texts = {key: self.text(key.kind, key.language) for key in ALL_TEMPLATE_KEYS}
        states = {} if self._overrides is None else {state.key: state for state in self._overrides.describe()}
        views = []
        for key in ALL_TEMPLATE_KEYS:
            state = states.get(str(key))
            active = state is not None and state.active
            baseline: BaselineStatus = "not_applicable"
            if state is not None and active:
                baseline = "stale" if state.stale else ("not_recorded" if state.based_on is None else "matches")
            views.append(
                ProblemTemplateView(
                    key=key,
                    text=texts[key],
                    source="override" if active else "default",
                    baseline_status=baseline,
                    error=None if state is None else state.error,
                )
            )
        return tuple(views)


def build_problem_template_registry(override_root: Path | None) -> ProblemTemplateRegistry:
    """Build a registry, with filesystem overrides when a directory is configured.

    Args:
        override_root: The configured override directory, or ``None``.

    Returns:
        The registry.
    """
    source = None if override_root is None else FilesystemProblemTemplateSource(override_root)
    return ProblemTemplateRegistry(source)


def ensure_valid_problem_template_tree(override_root: Path | None) -> None:
    """Refuse to continue while any problem template override is invalid.

    This is the startup check, and it fails closed on purpose: every replica runs
    it against the same tree, so a mistake stops a deploy instead of reaching only
    the replicas that happened to reread the file.

    Args:
        override_root: The configured override directory, or ``None``.

    Raises:
        ProblemTemplateError: Listing every problem, one per line.
    """
    if override_root is None:
        return
    problems = validate_override_tree(override_root)
    if not problems:
        return
    listing = "\n".join(f"  {problem}" for problem in problems)
    raise ProblemTemplateError(f"invalid problem template overrides in {override_root}:\n{listing}")
