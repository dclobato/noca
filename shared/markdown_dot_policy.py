#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Server-side rule for Graphviz (DOT) diagrams embedded in Markdown.

The browser draws fenced ```dot and ```graphviz blocks (``noca-graphviz.js``).
The server checks only their size: each block may hold at most
:data:`MAX_DOT_BLOCK_BYTES`, so one diagram cannot keep a layout busy for long.
It does not check DOT syntax (an invalid diagram is shown as source with a note)
and, by decision for #374, it does not inspect attributes: links and image
references inside a diagram are allowed. The browser still sanitizes the
drawn SVG against scripts.
"""

from __future__ import annotations

from collections.abc import Iterator

from markdown_it import MarkdownIt
from markdown_it.token import Token

MAX_DOT_BLOCK_BYTES = 64 * 1024
DOT_FENCE_LANGUAGES = frozenset({"dot", "graphviz"})


def dot_block_errors(md_text: str, *, label: str) -> list[str]:
    """Return the size errors of the Graphviz blocks in a Markdown text.

    Blocks are found anywhere in the document, including inside lists and
    blockquotes. The fence language is compared case-insensitively, which is
    stricter than the browser (it draws only the lowercase spellings).

    Args:
        md_text: Raw Markdown source.
        label: Name of the content in messages, e.g. ``"Markdown statement"``.

    Returns:
        list[str]: One message when any block is too large; empty otherwise.
    """
    oversized = sum(1 for body in _dot_blocks(md_text) if len(body.encode("utf-8")) > MAX_DOT_BLOCK_BYTES)
    if not oversized:
        return []
    limit_kb = MAX_DOT_BLOCK_BYTES // 1024
    return [f"{label}: each Graphviz diagram must be at most {limit_kb} KB ({oversized} too large)."]


def _dot_blocks(md_text: str) -> Iterator[str]:
    """Yield the body of every fenced Graphviz block in the document."""
    parser = MarkdownIt("commonmark", {"html": True})
    yield from _fence_bodies(parser.parse(md_text))


def _fence_bodies(tokens: list[Token]) -> Iterator[str]:
    """Walk a token tree and yield the content of Graphviz fences."""
    for token in tokens:
        if token.type == "fence" and _language(token.info) in DOT_FENCE_LANGUAGES:
            yield token.content
        if token.children:
            yield from _fence_bodies(token.children)


def _language(info: str) -> str:
    """Return the fence language: the first word of the info string, lowercased."""
    words = info.strip().split(maxsplit=1)
    return words[0].lower() if words else ""
