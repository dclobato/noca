#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The server's only Graphviz rule: at most 64 KB per diagram (#374).

Links, images and invalid syntax inside a diagram are accepted by decision;
these tests pin that as firmly as the size limit.
"""

from pathlib import Path

import pytest

from shared.markdown_dot_policy import MAX_DOT_BLOCK_BYTES, dot_block_errors
from shared.problem_statement_markdown import (
    validate_editorial_content,
    validate_explanation_content,
    validate_md_content,
)
from shared.services.problem_package.content import read_explanation, read_markdown_editorial, read_markdown_statement
from shared.services.problem_package.errors import PackageError
from shared.services.problem_package.testcase_archive import decode_testcase_explanation

_LIMIT_MESSAGE = "each Graphviz diagram must be at most 64 KB"


def _fence(body: str, language: str = "dot", marker: str = "```") -> str:
    """Return a fenced block whose content is exactly ``body`` plus its newline."""
    return f"{marker}{language}\n{body}\n{marker}\n"


def _body_of_size(size: int) -> str:
    """Return a DOT body whose fence content (body + newline) has ``size`` UTF-8 bytes."""
    head = "digraph { a -> b }\n//"
    return head + "x" * (size - len(head) - 1)


def test_links_images_and_invalid_syntax_are_accepted() -> None:
    """Attributes are not inspected and syntax is not checked on the server."""
    source = (
        _fence('digraph { a [URL="https://example.com" image="x.png"]; b [href="javascript:x"] }')
        + _fence("digraph { a -> ")
        + _fence('digraph { a [label=<<TABLE><TR><TD HREF="x"><IMG SRC="y"/></TD></TR></TABLE>>] }')
    )
    assert dot_block_errors(source, label="Markdown statement") == []
    assert validate_md_content(source) == []
    assert validate_editorial_content(source) == []
    assert validate_explanation_content(source) == []


def test_a_block_of_exactly_the_limit_is_accepted_and_one_byte_more_is_refused() -> None:
    """The limit counts the block's UTF-8 content, fence lines excluded."""
    at_limit = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES))
    over = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1))
    assert dot_block_errors(at_limit, label="X") == []
    assert dot_block_errors(over, label="Markdown statement") == [
        f"Markdown statement: {_LIMIT_MESSAGE} (1 too large)."
    ]


def test_multibyte_characters_count_as_bytes() -> None:
    """A label full of accented characters reaches the limit with fewer characters."""
    body = 'digraph { a [label="' + "é" * (MAX_DOT_BLOCK_BYTES // 2) + '"] }'
    assert len(body) < MAX_DOT_BLOCK_BYTES < len(body.encode("utf-8"))
    assert dot_block_errors(_fence(body), label="X")


@pytest.mark.parametrize("language", ["dot", "graphviz", "DOT", "GraphViz", "dot {.class}"])
@pytest.mark.parametrize("marker", ["```", "~~~"])
def test_every_graphviz_fence_spelling_is_checked(language: str, marker: str) -> None:
    """Both languages, either fence marker, any letter case, with or without extra info words."""
    source = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1), language, marker)
    assert dot_block_errors(source, label="X")


@pytest.mark.parametrize(
    "wrap",
    [
        lambda block: "- item\n\n" + "\n".join("  " + line for line in block.splitlines()) + "\n",
        lambda block: "\n".join("> " + line for line in block.splitlines()) + "\n",
    ],
    ids=["list item", "blockquote"],
)
def test_nested_blocks_are_checked(wrap) -> None:  # noqa: ANN001 - parametrized lambda
    """Blocks inside lists and blockquotes are drawn by the browser, so they count too."""
    source = wrap(_fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1)))
    assert dot_block_errors(source, label="X")


def test_other_fences_and_inline_code_are_ignored() -> None:
    """Only Graphviz fences are limited; other code may be as large as the document allows."""
    big = "x" * (MAX_DOT_BLOCK_BYTES + 10)
    source = _fence(big, "text") + _fence(big, "mermaid") + f"`{big}`\n"
    assert dot_block_errors(source, label="X") == []


def test_every_oversized_block_is_counted_in_one_message() -> None:
    """Several large diagrams produce one message with their count."""
    over = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1))
    source = over + "\nText.\n\n" + over + _fence("digraph { ok }")
    assert dot_block_errors(source, label="Markdown editorial") == [
        f"Markdown editorial: {_LIMIT_MESSAGE} (2 too large)."
    ]


def test_every_validator_applies_the_limit() -> None:
    """Statements (with or without links), editorials and explanations share the rule."""
    over = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1))
    assert any(_LIMIT_MESSAGE in error for error in validate_md_content(over))
    assert any(_LIMIT_MESSAGE in error for error in validate_md_content(over, allow_links=True))
    assert any(_LIMIT_MESSAGE in error for error in validate_editorial_content(over))
    assert any(_LIMIT_MESSAGE in error for error in validate_explanation_content(over))


def test_the_limit_is_reported_with_other_explanation_errors() -> None:
    """An explanation with a link and an oversized diagram reports both problems."""
    over = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1))
    errors = validate_explanation_content("[x](https://example.com)\n\n" + over)
    assert len(errors) == 2
    assert "disallowed content: link" in errors[0]
    assert _LIMIT_MESSAGE in errors[1]


def _write(tmp_path: Path, name: str, text: str) -> Path:
    """Write a package member and return its path."""
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_package_readers_refuse_oversized_diagrams(tmp_path: Path) -> None:
    """Problem import, editorial import and both explanation readers (file and ZIP) apply the limit."""
    over = _fence(_body_of_size(MAX_DOT_BLOCK_BYTES + 1))
    with pytest.raises(PackageError, match=_LIMIT_MESSAGE):
        read_markdown_statement(_write(tmp_path, "statement.md", over))
    with pytest.raises(PackageError, match=_LIMIT_MESSAGE):
        read_markdown_editorial(_write(tmp_path, "editorial.md", over))
    with pytest.raises(PackageError, match=_LIMIT_MESSAGE):
        read_explanation(_write(tmp_path, "explanation.txt", over), 1)
    # The ZIP reader behind single-case and bulk replacement reports a ValueError.
    with pytest.raises(ValueError, match=_LIMIT_MESSAGE):
        decode_testcase_explanation(over.encode(), 1)


def test_package_readers_accept_invalid_or_linked_diagrams_under_the_limit(tmp_path: Path) -> None:
    """Syntax is never validated on the server, and links stay allowed by decision."""
    # Readers trim surrounding whitespace, so the source ends at the closing fence.
    source = ("Statement.\n\n" + _fence('digraph { a -> [URL="https://example.com"] ')).rstrip()
    assert read_markdown_statement(_write(tmp_path, "statement.md", source)).text == source
    assert read_markdown_editorial(_write(tmp_path, "editorial.md", source)) == source
    assert read_explanation(_write(tmp_path, "explanation.txt", source), 1) == source
    assert decode_testcase_explanation(source.encode(), 1) == source
