#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared helpers for Markdown-based statements, editorials, and test-case explanations."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import unescape
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markdown_sanitize import sanitize_markdown_statement

from shared.markdown_dot_policy import dot_block_errors

_MAX_MARKDOWN_BYTES = 512 * 1024
_LINK_FEATURE = "link"
_IMAGE_FEATURE = "image"
# Mirror marked's GFM autolinks, which the browser renders as links although CommonMark (and so
# markdown-it) leaves them as plain text: bare ``http(s)://``/``ftp://``/``www.`` URLs and e-mail
# addresses (rendered as ``mailto:``). The URL branch comes first so an address inside a URL is
# part of that URL rather than a separate e-mail match.
_GFM_AUTOLINK = re.compile(
    r"(?P<url>(?:(?:https?|ftp)://|www\.)(?:[A-Za-z0-9-]+\.?)+[^\s<]*)"
    r"|(?P<email>(?<![A-Za-z0-9._+-])[A-Za-z0-9._+-]+@[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*[A-Za-z0-9])+(?![-_]))",
    re.IGNORECASE,
)
# Marked removes trailing prose punctuation before constructing a URL autolink.
# Look past whole punctuation runs to reach the same result without stripping
# one character per iteration (quadratic for a long trailing punctuation run).
_GFM_BACKPEDAL = re.compile(
    r"""(?:[^?!.,:;*_'"~()&]+|\([^)]*\)|&(?![a-zA-Z0-9]+;$)|[?!.,:;*_'"~)]+(?=[^?!.,:;*_'"~)]))+"""
)
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x20\x7f-\x9f]")


def validate_md_content(md_text: str, *, allow_links: bool = False) -> list[str]:
    """Validate a Markdown problem statement.

    The sanitizer is used only as a validator: callers store the author's text,
    not the reformatted one. It always reports links as a removed feature, so a
    surface that legitimately links out (the announcement board) opts in with
    ``allow_links``; raw HTML and images stay refused either way. Graphviz
    blocks follow :func:`shared.markdown_dot_policy.dot_block_errors` in both
    modes.

    Args:
        md_text: Raw Markdown statement text.
        allow_links: Accept inline links, autolinks, and bare URLs.

    Returns:
        list[str]: Validation error messages. Empty when the content is valid.
    """
    errors: list[str] = []
    sanitized = sanitize_markdown_statement(md_text)
    removed = [feature for feature in sanitized.removed_features if not (allow_links and feature == _LINK_FEATURE)]
    if removed:
        features = ", ".join(removed)
        errors.append(f"Markdown statement contains disallowed content: {features}.")
    if len(md_text.encode("utf-8")) > _MAX_MARKDOWN_BYTES:
        errors.append("Markdown statement cannot be larger than 512 KB.")
    errors.extend(dot_block_errors(md_text, label="Markdown statement"))
    return errors


def validate_editorial_content(md_text: str) -> list[str]:
    """Validate a Markdown problem editorial.

    Editorials may link to and embed external resources, so unlike statements
    they accept absolute HTTP(S) link and image destinations. Raw HTML is still
    refused. Destinations are read from the parsed Markdown (inline, reference
    and autolink forms), so code spans and fences stay literal. Nothing is
    fetched or resolved. Graphviz blocks follow
    :func:`shared.markdown_dot_policy.dot_block_errors`.

    Args:
        md_text: Raw Markdown editorial text.

    Returns:
        list[str]: Validation error messages. Empty when the content is valid.
    """
    errors: list[str] = []
    removed = [
        feature
        for feature in sanitize_markdown_statement(md_text).removed_features
        if feature not in {_LINK_FEATURE, _IMAGE_FEATURE}
    ]
    if removed:
        errors.append(f"Markdown editorial contains disallowed content: {', '.join(removed)}.")
    if rejected := _invalid_destinations(md_text):
        errors.append(
            "Markdown editorial links and images must use absolute http:// or https:// URLs "
            f"without credentials; rejected: {', '.join(rejected[:3])}."
        )
    if len(md_text.encode("utf-8")) > _MAX_MARKDOWN_BYTES:
        errors.append("Markdown editorial cannot be larger than 512 KB.")
    errors.extend(dot_block_errors(md_text, label="Markdown editorial"))
    return errors


def validate_explanation_content(md_text: str) -> list[str]:
    """Validate local-only test-case Markdown.

    No overall size limit is imposed here (archive and member limits apply
    elsewhere); the only size rule is the per-diagram limit of
    :func:`shared.markdown_dot_policy.dot_block_errors`. Code spans and fences
    remain literal. Callers retain the submitted source and reject the whole
    operation when this returns errors.

    Args:
        md_text: Raw Markdown explanation text.

    Returns:
        list[str]: Validation error messages. Empty when the content is valid.
    """
    errors: list[str] = []
    removed = set(sanitize_markdown_statement(md_text).removed_features)
    if _markdown_destinations(md_text):
        removed.add(_LINK_FEATURE)
    if removed:
        errors.append(f"Test-case explanation contains disallowed content: {', '.join(sorted(removed))}.")
    errors.extend(dot_block_errors(md_text, label="Test-case explanation"))
    return errors


def _invalid_destinations(md_text: str) -> list[str]:
    """Return the link/image destinations that break the editorial URL policy."""
    return [dest for dest in _markdown_destinations(md_text) if not _is_allowed_destination(dest)]


def _markdown_destinations(md_text: str) -> list[str]:
    """Collect explicit, reference, and GFM destinations outside literal code."""
    parser = MarkdownIt("commonmark", {"html": True})
    # Keep the original spelling of entities and escapes: Marked autolinks raw
    # text, before decoding these into literal characters.
    parser.disable("text_join")
    # markdown-it drops unsafe schemes as plain text; accept every destination so the policy can reject them.
    parser.validateLink = lambda _url: True  # type: ignore[method-assign,assignment]
    # Inspect decoded destinations before markdown-it percent-encodes controls.
    # Otherwise a literal tab becomes %09 and incorrectly passes this policy.
    parser.normalizeLink = lambda url: url  # type: ignore[method-assign]
    env: dict[str, object] = {}
    tokens = parser.parse(md_text, env)
    destinations = [*_token_destinations(tokens), *_gfm_autolinks(tokens)]
    references = env.get("references")
    if isinstance(references, dict):
        destinations.extend(str(ref.get("href", "")) for ref in references.values() if isinstance(ref, dict))
    return list(dict.fromkeys(destinations))


def _token_destinations(tokens: list[Token]) -> Iterator[str]:
    """Yield every link and image destination in a parsed token tree."""
    for token in tokens:
        if token.type == "link_open":
            yield str(token.attrGet("href") or "")
        elif token.type == "image":
            yield str(token.attrGet("src") or "")
        if token.children and token.type != "image":
            yield from _token_destinations(token.children)


def _gfm_autolinks(tokens: list[Token], *, in_link: bool = False) -> Iterator[str]:
    """Yield the destinations the GFM renderer would create from bare URLs and e-mail addresses.

    Text inside code spans, fences, existing links and image alternative text is never
    autolinked, so only ``text`` tokens outside a link are inspected. Adjacent text pieces are
    joined using their raw spelling so escapes and entities remain literal.
    """
    pending = ""
    for token in tokens:
        if token.type in {"text", "text_special"} and not in_link:
            pending += token.markup if token.type == "text_special" else token.content
            continue
        yield from _scan_autolinks(pending)
        pending = ""
        if token.type == "link_open":
            in_link = True
        elif token.type == "link_close":
            in_link = False
        if token.children and token.type != "image":
            yield from _gfm_autolinks(token.children, in_link=in_link)
    yield from _scan_autolinks(pending)


def _scan_autolinks(text: str) -> Iterator[str]:
    """Yield the destination of each GFM autolink found in plain text."""
    for match in _GFM_AUTOLINK.finditer(text):
        if match.group("email"):
            yield "mailto:" + match.group("email")
        else:
            url = match.group("url")
            while trimmed := _GFM_BACKPEDAL.match(url):
                if trimmed.group() == url:
                    break
                url = trimmed.group()
            url = unescape(url)
            yield "http://" + url if url.lower().startswith("www.") else url


def _is_allowed_destination(destination: str) -> bool:
    """Return whether a destination is an absolute HTTP(S) URL with a host and no credentials."""
    if _CONTROL_CHARACTERS.search(destination):
        return False
    try:
        parts = urlsplit(destination)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.hostname) and "@" not in parts.netloc
