#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Template tests for problem-detail sample testcase layout."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


PARTIAL = ROOT / "shared/template/_partials/sample_test_cases.html"
PAGES = (ROOT / "arena/template/problems/problem_detail.html", ROOT / "web/template/contest/problem_detail.html")
INCLUDE = '{% include "_partials/sample_test_cases.html" %}'


def test_sample_cards_stack_input_above_output() -> None:
    """The shared sample card renders input above output, for standard and checker problems."""
    template = PARTIAL.read_text(encoding="utf-8")
    start = template.index("{% for ordinal, in_text, out_text, explanation in sample_cases %}")
    block = template[start : template.index("{% endfor %}", start)]
    assert 'class="row' not in block
    assert "col-md-6" not in block
    assert block.index("Input") < block.index("Output")


def test_both_problem_pages_render_samples_with_the_shared_card() -> None:
    """Neither page keeps a sample card of its own."""
    for template_path in PAGES:
        template = template_path.read_text(encoding="utf-8")
        assert template.count(INCLUDE) == 1, template_path.name
        assert ">Input<" not in template and ">Output<" not in template, template_path.name


def test_interactive_problems_render_interactions_instead_of_sample_test_cases() -> None:
    """An interactive problem's public examples are conversations, not test cases.

    The two are mutually exclusive branches of one ``samples_unavailable`` /
    ``has_custom_validator`` chain, so an interactive problem structurally cannot
    reach the sample-test-case loop — and therefore cannot leak a secret case's
    input or a nonexistent expected output.
    """
    for template_path in PAGES:
        template = template_path.read_text(encoding="utf-8")

        unavailable_at = template.index("{% if samples_unavailable %}")
        gate_at = template.index("{% elif has_custom_validator %}")
        interactions_at = template.index("{% for interaction in sample_interactions %}")
        sample_loop_at = template.index(INCLUDE)

        # The unavailable notice guards both branches; the interactive branch
        # renders conversations and the sample-test-case card lives past it.
        assert unavailable_at < gate_at < interactions_at < sample_loop_at, template_path.name
        # With the branches split, no inner interactive gate is left to get wrong.
        assert "{% if not has_custom_validator %}" not in template, template_path.name
