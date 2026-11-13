#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Template context for the pages that show problem authoring templates.

Web and Arena render the same partials, so the context they need is built here
once rather than in each module's routes.
"""

from __future__ import annotations

from typing import Any

from shared.enumerations import StatementLanguage
from shared.services.problem_templates.catalogue import DEFAULT_TEMPLATE_LANGUAGE, ProblemTemplateKind
from shared.services.problem_templates.registry import ProblemTemplateRegistry


def guidelines_modal_context(registry: ProblemTemplateRegistry) -> dict[str, Any]:
    """Return what `_partials/problem_guidelines_modal.html` needs.

    Args:
        registry: The module's problem template registry.

    Returns:
        The guidelines in every language and the language shown first.
    """
    return {
        "guidelines": registry.texts_by_language(ProblemTemplateKind.GUIDELINES),
        "template_languages": list(StatementLanguage),
        "default_template_language": DEFAULT_TEMPLATE_LANGUAGE.value,
    }


def editor_templates_context(
    registry: ProblemTemplateRegistry,
    *,
    language_source: str,
    language_select: bool = False,
) -> dict[str, Any]:
    """Return what `_partials/problem_template_sources.html` needs on a creation editor.

    Args:
        registry: The module's problem template registry.
        language_source: Id of the ``<select>`` whose value picks the starter
            language -- Arena's statement language, or the template-only select.
        language_select: Render a template-only language select. Contest
            problems store no statement language, so Web needs one of its own.

    Returns:
        The statement and editorial starters in every language, keyed by kind
        and then language code, plus the language list, the default, and how
        the language is chosen.
    """
    return {
        "problem_templates": {
            ProblemTemplateKind.STATEMENT.value: registry.texts_by_language(ProblemTemplateKind.STATEMENT),
            ProblemTemplateKind.EDITORIAL.value: registry.texts_by_language(ProblemTemplateKind.EDITORIAL),
        },
        "template_languages": list(StatementLanguage),
        "default_template_language": DEFAULT_TEMPLATE_LANGUAGE.value,
        "template_language_source": language_source,
        "show_template_language_select": language_select,
    }
