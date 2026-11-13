#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Refusing to save a problem whose statement or editorial is still a starter.

A new problem's editor opens with the starters filled in, so an author who saves
without writing would publish placeholder text. Web and Arena both run this
check before anything is written, on creation and on edit.
"""

from __future__ import annotations

from shared.services.problem_templates.catalogue import ProblemTemplateKind
from shared.services.problem_templates.registry import ProblemTemplateRegistry

UNEDITED_TEMPLATE_FLASH = (
    "The problem was not saved: its statement or editorial still holds the unedited template. "
    "Write the statement, and write the editorial or clear it."
)
UNEDITED_STATEMENT_ERROR = "The statement still holds the unedited template. Replace it with the problem's statement."
UNEDITED_EDITORIAL_ERROR = (
    "The editorial still holds the unedited template. Write the editorial, or clear the field to save without one."
)


def unedited_template_errors(
    registry: ProblemTemplateRegistry,
    *,
    statement: str | None,
    editorial: str | None,
) -> dict[ProblemTemplateKind, str]:
    """Return an error for each field that still holds an unedited starter.

    Args:
        registry: The module's problem template registry.
        statement: The Markdown statement that would be saved, or ``None`` when
            none is (a Contest problem whose statement is a PDF).
        editorial: The editorial that would be saved, or ``None``.

    Returns:
        ``{kind: message}`` for the statement and/or editorial; empty when both
        were written (or left empty) by the author.
    """
    errors: dict[ProblemTemplateKind, str] = {}
    if registry.is_boilerplate(ProblemTemplateKind.STATEMENT, statement):
        errors[ProblemTemplateKind.STATEMENT] = UNEDITED_STATEMENT_ERROR
    if registry.is_boilerplate(ProblemTemplateKind.EDITORIAL, editorial):
        errors[ProblemTemplateKind.EDITORIAL] = UNEDITED_EDITORIAL_ERROR
    return errors
