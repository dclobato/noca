#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Problem authoring templates: guidelines, statement and editorial starters.

The packaged defaults live in ``shared/problem_template/``; an operator may
replace any of them through ``NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR``.
"""

from shared.services.problem_templates.catalogue import (
    ALL_TEMPLATE_KEYS,
    DEFAULT_TEMPLATE_LANGUAGE,
    PACKAGED_TEMPLATE_DIR,
    ProblemTemplateKey,
    ProblemTemplateKind,
    normalize_template_text,
    resolve_template_language,
)
from shared.services.problem_templates.guard import (
    UNEDITED_EDITORIAL_ERROR,
    UNEDITED_STATEMENT_ERROR,
    UNEDITED_TEMPLATE_FLASH,
    unedited_template_errors,
)
from shared.services.problem_templates.loader import (
    ProblemTemplate,
    ProblemTemplateError,
    ProblemTemplateReadError,
    baseline_marker,
    default_digest,
    packaged_template,
)
from shared.services.problem_templates.overrides import FilesystemProblemTemplateSource, validate_override_tree
from shared.services.problem_templates.registry import (
    ProblemTemplateRegistry,
    ProblemTemplateView,
    build_problem_template_registry,
    ensure_valid_problem_template_tree,
)
from shared.services.problem_templates.view import editor_templates_context, guidelines_modal_context

__all__ = [
    "ALL_TEMPLATE_KEYS",
    "DEFAULT_TEMPLATE_LANGUAGE",
    "PACKAGED_TEMPLATE_DIR",
    "FilesystemProblemTemplateSource",
    "ProblemTemplate",
    "ProblemTemplateError",
    "ProblemTemplateKey",
    "ProblemTemplateKind",
    "ProblemTemplateReadError",
    "ProblemTemplateRegistry",
    "ProblemTemplateView",
    "UNEDITED_EDITORIAL_ERROR",
    "UNEDITED_STATEMENT_ERROR",
    "UNEDITED_TEMPLATE_FLASH",
    "baseline_marker",
    "build_problem_template_registry",
    "default_digest",
    "editor_templates_context",
    "ensure_valid_problem_template_tree",
    "guidelines_modal_context",
    "normalize_template_text",
    "packaged_template",
    "resolve_template_language",
    "unedited_template_errors",
    "validate_override_tree",
]
