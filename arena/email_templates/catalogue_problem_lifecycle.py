#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena problem-lifecycle email template definitions."""

from pathlib import Path

from shared.services.email_templates import EmailTemplateDefinition

_DEFAULTS = Path(__file__).with_name("defaults")

PROBLEM_LIFECYCLE_EMAIL_TEMPLATE_DEFINITIONS = (
    EmailTemplateDefinition(
        key="problem_retired",
        default_path=_DEFAULTS / "problem_retired.toml",
        subject_placeholders=frozenset({"arena_number"}),
        body_placeholders=frozenset({"manager_name", "arena_number", "problem_title", "sets", "problem_url"}),
        required_placeholders=frozenset({"problem_url"}),
        sample_values={
            "manager_name": "Grace Hopper",
            "arena_number": "42",
            "problem_title": "Example problem",
            "sets": "Algorithms 101 / Week 3",
            "problem_url": "https://arena.example/problems/42",
        },
    ),
    EmailTemplateDefinition(
        key="problem_purged",
        default_path=_DEFAULTS / "problem_purged.toml",
        subject_placeholders=frozenset({"arena_number"}),
        body_placeholders=frozenset({"manager_name", "arena_number", "problem_title", "sets"}),
        required_placeholders=frozenset(),
        sample_values={
            "manager_name": "Grace Hopper",
            "arena_number": "42",
            "problem_title": "Example problem",
            "sets": "Algorithms 101 / Week 3",
        },
    ),
)
