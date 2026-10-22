#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for the editorial Markdown policy (external HTTP(S) links and images)."""

from __future__ import annotations

import pytest

from shared.problem_statement_markdown import validate_editorial_content, validate_md_content

ACCEPTED = [
    "[Explanation](https://example.org/solution?a=1&b=%20#frag)",
    '![Graph](http://example.org:8080/graph.png "Title")',
    "[![Alt](https://img.example/x)](https://example.org)",
    "<https://example.org>",
    "Visit https://example.org now",
    "![Ref][r]\n\n[r]: https://example.org/i.png",
    "`[x](javascript:alert(1))`",
    "```\n![x](/relative.png)\n```",
    "Math $x^2$",
]

REJECTED = [
    "[a](/relative)",
    "[a](#fragment)",
    "[a](//example.org/x)",
    "[a](javascript:alert(1))",
    "[a](JaVaScRiPt:alert(1))",
    "[a](&#106;avascript:alert(1))",
    "![a](data:image/png;base64,AAAA)",
    "[a](mailto:me@example.org)",
    "[a](ftp://example.org/f)",
    "[a](file:///etc/passwd)",
    "[a](blob:https://example.org/resource)",
    "[a](vbscript:msgbox(1))",
    "[a](https://)",
    "[a](http:///path)",
    "[a](https://example.org:invalid)",
    "[a](<https://example.org/\x01x>)",
    "![a](<https://example.org/&#9;x>)",
    "[a](https://user:pw@example.org)",
    "![a](images/local.png)",
    "[a][r]\n\n[r]: /relative",
    '<img src="https://example.org/x.png">',
    '<a href="https://example.org">x</a>',
    "<script>alert(1)</script>",
]


@pytest.mark.parametrize("text", ACCEPTED)
def test_editorial_accepts_http_destinations(text: str) -> None:
    assert validate_editorial_content(text) == []


@pytest.mark.parametrize("text", REJECTED)
def test_editorial_rejects_unsafe_destinations_and_html(text: str) -> None:
    assert validate_editorial_content(text)


def test_editorial_size_boundary() -> None:
    assert validate_editorial_content("a" * 524288) == []
    assert validate_editorial_content("a" * 524289)


def test_statement_policy_still_rejects_links_and_images() -> None:
    assert validate_md_content("[a](https://example.org)")
    assert validate_md_content("![a](https://example.org/x.png)")


@pytest.mark.parametrize(
    "text",
    [
        "Contact me@example.org",
        "- mail first.last+tag@sub.example.org now",
        "> quoted me@example.org",
        "**me@example.org**",
        "See ftp://example.org/file",
        "See https://user:secret@localhost/x now",
        "- www.example.org then ftp://example.org",
        "text FTP://EXAMPLE.ORG/x",
        "https://user&#64;example.org",
    ],
)
def test_editorial_rejects_bare_gfm_autolinks_that_break_the_policy(text: str) -> None:
    assert validate_editorial_content(text)


@pytest.mark.parametrize(
    "text",
    [
        "Contact `me@example.org`",
        "```\nme@example.org\n```",
        "[me@example.org](https://example.org/contact)",
        "Write at example dot org",
        "me\\@example.org",
        "me&#64;example.org",
        "ftp&#58;//example.org",
        "https://example.org:8080.",
        "https://example.org:8080,",
        "https://example.org:8080)",
        "![me@example.org](https://example.org/image.png)",
        "![Contact [email](mailto:me@example.org)](https://example.org/image.png)",
        "See https://example.org/contact/me@example.org",
        "See https://example.org/a, www.example.org and http://localhost:8000/x.",
        "`ftp://example.org` and `https://u:p@h/x`",
        "[ftp://example.org](https://example.org)",
    ],
)
def test_editorial_keeps_literal_or_linked_email_text(text: str) -> None:
    assert validate_editorial_content(text) == []


def test_editorial_long_punctuation_run_is_prose_after_a_url() -> None:
    """A large punctuation suffix must be trimmed as a run, not one character at a time."""
    assert validate_editorial_content("https://example.org:8080" + "." * 100_000) == []
