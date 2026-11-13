#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Web's problem authoring templates, wired to its override setting.

Built on first use rather than at import, so the settings are read only when a
page or the startup check needs them.
"""

from __future__ import annotations

from functools import cache

from shared.services.problem_templates import (
    ProblemTemplateKind,
    ProblemTemplateRegistry,
    build_problem_template_registry,
    ensure_valid_problem_template_tree,
    unedited_template_errors,
)


@cache
def web_problem_templates() -> ProblemTemplateRegistry:
    """Return Web's process-wide registry of problem templates.

    Cached: the override source it holds keeps the per-file cache that decides
    when a published file is reread.
    """
    from web.config import settings

    return build_problem_template_registry(settings.PROBLEM_TEMPLATE_OVERRIDE_DIR)


def validate_problem_template_overrides() -> None:
    """Refuse to start while any published problem template override is invalid.

    Raises:
        ProblemTemplateError: If a file in the override directory is invalid or
            is not named after a catalogue template.
    """
    from web.config import settings

    ensure_valid_problem_template_tree(settings.PROBLEM_TEMPLATE_OVERRIDE_DIR)


_FIELD_BY_KIND = {
    ProblemTemplateKind.STATEMENT: "md_content",
    ProblemTemplateKind.EDITORIAL: "editorial",
}


def unedited_template_field_errors(md_content: str | None, editorial: str) -> dict[str, str]:
    """Return form-field errors for a statement or editorial that is still a starter.

    Args:
        md_content: The Markdown statement that would be saved, or ``None`` when
            the statement is a PDF or left unchanged.
        editorial: The submitted editorial.

    Returns:
        ``{field name: message}`` in Web's form vocabulary; empty when both
        fields were written (or the editorial left empty) by the author.
    """
    errors = unedited_template_errors(web_problem_templates(), statement=md_content, editorial=editorial)
    return {_FIELD_BY_KIND[kind]: message for kind, message in errors.items()}
