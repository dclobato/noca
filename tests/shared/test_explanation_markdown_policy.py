#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The local-only explanation policy applies before any case save or import."""

from pathlib import Path

import pytest

from shared.problem_statement_markdown import validate_explanation_content
from shared.services.problem_package.content import read_explanation
from shared.services.problem_package.errors import PackageError
from shared.services.problem_package.testcase_archive import decode_testcase_explanation
from shared.services.problem_package.testcase_output_policy import TestCaseOutputPolicy
from shared.services.problem_save_errors import PendingOpsError
from shared.services.testcase_pending_ops import (
    CaseContent,
    PendingTestCaseOps,
    submitted_case_rows,
    validate_submitted_case_rows,
)
from shared.services.testcase_save_plan import CurrentCase, build_desired_cases


@pytest.mark.parametrize(
    "source",
    [
        "[link](https://example.org)",
        "[local](../file)",
        "[anchor](#heading)",
        "![image](data:image/png;base64,abc)",
        "![image](/local.png)",
        "<https://example.org>",
        "[ref][x]\n\n[x]: https://example.org",
        "[unused]: /local",
        "https://example.org",
        "HTTP://example.org",
        "www.example.org",
        "ftp://example.org",
        "me@example.org",
        "<span>HTML</span>",
        "[encoded](jav&#x61;script:alert(1))",
    ],
)
def test_explanations_reject_destinations_at_all_shared_boundaries(source: str, tmp_path: Path) -> None:
    """UI, ZIP, package, and staged saves use the same policy."""
    assert validate_explanation_content(source)
    with pytest.raises(ValueError, match="Explanation for ordinal 3"):
        decode_testcase_explanation(source.encode(), 3)
    member = tmp_path / "003.txt"
    member.write_text(source)
    with pytest.raises(PackageError, match="Explanation for test case 3"):
        read_explanation(member, 3)
    content = CaseContent(input_bytes=b"in", output_bytes=b"out", explanation=source)
    for ops in (
        PendingTestCaseOps(added=(content,)),
        PendingTestCaseOps(replacements={"old": content}),
        PendingTestCaseOps(bulk_cases=(content,)),
    ):
        with pytest.raises(PendingOpsError, match="explanation contains disallowed"):
            build_desired_cases([CurrentCase(id="old", ordinal=1, is_sample=False)], ops, interactive=False)


@pytest.mark.parametrize(
    "source",
    [
        "",
        "**bold** $x^2$\n\n| a | b |\n| - | - |\n| 1 | 2 |",
        "::: align center\n\nCentered.\n\n```mermaid\ngraph TD; A-->B\n```",
        "`https://example.org` and `me@example.org`\n\n```\n![image](/x) <b>literal</b>\n```",
        "é" * (512 * 1024),
    ],
)
def test_explanations_accept_local_markdown_without_a_new_size_cap(source: str) -> None:
    assert validate_explanation_content(source) == []
    assert decode_testcase_explanation(source.encode(), 1) == source


def test_sparse_row_errors_retain_source_and_explanation_only_drafts() -> None:
    form = {
        "tc_in_0": "  input\n",
        "tc_out_0": " output ",
        "tc_explanation_0": "**why**",
        "tc_is_sample_0": "true",
        "tc_explanation_2": " explanation only ",
        "tc_in_3": "in",
        "tc_explanation_3": "  https://example.org  ",
        "tc_explanation_4": "  ",
    }
    rows = validate_submitted_case_rows(submitted_case_rows(form))
    assert [row.index for row in rows] == [0, 2, 3, 4]
    assert rows[0].input_text == form["tc_in_0"]
    assert rows[0].is_sample
    assert rows[1].has_content and rows[1].error_field == "input"
    assert rows[1].explanation == form["tc_explanation_2"]
    assert rows[2].error_field == "explanation"
    assert rows[2].explanation == form["tc_explanation_3"]
    assert not rows[3].has_content and not rows[3].error


def test_form_feedback_and_save_gate_parse_each_case_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Form feedback reuses immutable case validation, while raw service input is still checked."""
    from shared.services import testcase_pending_ops

    calls = []
    original = testcase_pending_ops.validate_explanation_content

    def observe(source: str) -> list[str]:
        calls.append(source)
        return original(source)

    monkeypatch.setattr(testcase_pending_ops, "validate_explanation_content", observe)
    rows, contents = testcase_pending_ops.parse_inline_case_submission(
        {"tc_in_3": "in", "tc_explanation_3": "**why**"}, output_policy=TestCaseOutputPolicy.REQUIRED
    )
    assert not rows[0].error
    build_desired_cases([], PendingTestCaseOps(added=contents), interactive=False)
    assert calls == ["**why**"]
    with pytest.raises(PendingOpsError, match="tc_explanation_8"):
        case = testcase_pending_ops.SubmittedCaseRow(8, "in", "out", "https://bad.example", False)
        content = case.to_content(output_policy=TestCaseOutputPolicy.REQUIRED)
        build_desired_cases([], PendingTestCaseOps(added=(content,)), interactive=False)
