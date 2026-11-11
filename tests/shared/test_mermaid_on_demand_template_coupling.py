#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Diagram libraries are fetched on demand by ``noca-markdown.js``, never included by a template.

That covers Mermaid (#375) and Graphviz: ``noca-graphviz.js``, its worker and Viz.js (#374).

The module reads the vendor directory from its own tag's ``data-noca-vendor-base``,
so every tag that loads it must carry the attribute. The renderer's print skeleton
uses literal ``src="/static/…"`` paths instead of ``url_for``, which is why its tree
and that form are scanned explicitly rather than through ``_template_coupling``.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_ROOTS = (
    ROOT / "web" / "template",
    ROOT / "arena" / "template",
    ROOT / "shared" / "template",
    ROOT / "renderer" / "templates",
)

# One opening <script> tag, across line breaks. Jinja expressions in attributes never contain ">".
_SCRIPT_TAG = re.compile(r"<script\b[^>]*>", re.DOTALL)
# Both include forms: `url_for(..., path='noca-markdown.js')` and the renderer's literal path.
_LOADS_PIPELINE = re.compile(r"""path=['"]noca-markdown\.js['"]|src="/static/js/noca-markdown\.js\"""")
_VENDOR_BASE = re.compile(r'data-noca-vendor-base="([^"]*)"')
# Any diagram script file (Mermaid, Viz.js, the Graphviz step and its worker); help text
# that merely mentions Mermaid or Graphviz is fine.
_DIAGRAM_ASSET = re.compile(r"(?:mermaid|viz|noca-graphviz)[\w.-]*\.js", re.IGNORECASE)

URL_FOR_VENDOR_BASE = "{{ request.url_for('static_vendor', path='') }}"
RENDERER_VENDOR_BASE = "/static/vendor/"
EXPECTED_LOADERS = {
    "web/template/_base.html",
    "arena/template/_base.html",
    "arena/template/problems/editorial_view.html",
    "web/template/contest/problem_print.html",
    "renderer/templates/_base.html",
}


def _templates() -> list[Path]:
    """Return every HTML template the Markdown pipeline can be loaded from."""
    return sorted(path for root in TEMPLATE_ROOTS for path in root.rglob("*.html"))


def _pipeline_tags() -> dict[str, list[str]]:
    """Map each template that loads ``noca-markdown.js`` to its loading tags."""
    found: dict[str, list[str]] = {}
    for path in _templates():
        tags = [tag for tag in _SCRIPT_TAG.findall(path.read_text()) if _LOADS_PIPELINE.search(tag)]
        if tags:
            found[path.relative_to(ROOT).as_posix()] = tags
    return found


def test_no_template_includes_a_diagram_library() -> None:
    """The pipeline owns diagram downloads; a template listing one would reload megabytes on every page."""
    offenders = [path.relative_to(ROOT).as_posix() for path in _templates() if _DIAGRAM_ASSET.search(path.read_text())]
    assert offenders == []


def test_every_pipeline_tag_names_the_vendor_directory() -> None:
    """Each tag loading the module tells it where to fetch Mermaid from."""
    found = _pipeline_tags()
    assert found.keys() >= EXPECTED_LOADERS
    for template, tags in found.items():
        for tag in tags:
            match = _VENDOR_BASE.search(tag)
            assert match, f"{template} loads noca-markdown.js without data-noca-vendor-base"
            expected = RENDERER_VENDOR_BASE if template.startswith("renderer/") else URL_FOR_VENDOR_BASE
            assert match.group(1) == expected, template


def test_prose_mentions_are_not_mistaken_for_loaders() -> None:
    """Jinja comments naming the module are not script tags, so they need no attribute."""
    found = _pipeline_tags()
    assert "arena/template/classes/board_detail.html" not in found
    assert "shared/template/_partials/announcement_detail.html" not in found
    assert "noca-markdown.js" in (ROOT / "arena/template/classes/board_detail.html").read_text()
