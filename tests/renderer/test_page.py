#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The renderer's print page and its asset allowlist (#19).

Contract: only the fictitious render origin serves anything, only from the
allowlisted trees and file types, never outside them; template fields and
Markdown are escaped, and the Markdown container is owned by print.js rather
than the module's auto-init.
"""

from __future__ import annotations

import pytest

from renderer.page import PAGE_PATH, RENDER_ORIGIN, build_page, resolve_asset, samples_need_stacking
from shared.services.render_spool import RenderJobSpec, RenderTemplate


@pytest.mark.parametrize(
    "path",
    [
        "/static/vendor/marked.min.js",
        "/static/vendor/katex.min.css",
        "/static/vendor/fonts/KaTeX_Main-Regular.woff2",
        "/static/js/noca-markdown.js",
        "/static/shared-css/common.css",
        "/static/shared-css/tokens.css",
        "/renderer/print.js",
        "/renderer/print.css",
    ],
)
def test_allowlisted_assets_resolve(path: str) -> None:
    resolved = resolve_asset(RENDER_ORIGIN + path)
    assert resolved is not None
    assert resolved[0].is_file()


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/static/vendor/marked.min.js",
        "https://render.noca.invalid.evil.example/static/vendor/marked.min.js",
        RENDER_ORIGIN + "/static/vendor/../../pyproject.toml",
        RENDER_ORIGIN + "/static/vendor/%2e%2e/%2e%2e/config.py",
        RENDER_ORIGIN + "/renderer/../config.py",
        RENDER_ORIGIN + "/static/vendor/missing.js",
        RENDER_ORIGIN + "/etc/passwd",
        RENDER_ORIGIN + PAGE_PATH,
    ],
)
def test_everything_else_is_refused(url: str) -> None:
    assert resolve_asset(url) is None


def test_document_page_escapes_markdown_and_leaves_rendering_to_print_js() -> None:
    html = build_page(RenderJobSpec(RenderTemplate.DOCUMENT, markdown="# Hi\n\n<script>alert(1)</script>"))

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)" not in html
    assert "data-noca-markdown" not in html.split("<body", 1)[1]
    assert '<script src="/renderer/print.js"></script>' in html


def test_cover_page_escapes_fields_and_omits_empty_ones() -> None:
    html = build_page(RenderJobSpec(RenderTemplate.COVER, fields={"title": "A <b>&</b> B"}))

    assert "A &lt;b&gt;&amp;&lt;/b&gt; B" in html
    assert "noca-print-cover-footer" not in html
    assert "noca-print-cover-eyebrow" not in html
    assert "noca-print-cover-colophon" not in html


def test_cover_page_prints_the_colophon_beneath_the_footer() -> None:
    fields = {"title": "T", "footer": "https://example.org", "colophon": "Powered by <NOCA> 1.0"}
    html = build_page(RenderJobSpec(RenderTemplate.COVER, fields=fields))

    assert html.index("noca-print-cover-footer") < html.index("noca-print-cover-colophon")
    assert "Powered by &lt;NOCA&gt; 1.0" in html


def _problem_spec(**data: object) -> RenderJobSpec:
    base: dict[str, object] = {
        "label": "A",
        "title": "Soma <b>",
        "author": None,
        "color": "#1a2b3c",
        "image": None,
        "statement": "markdown",
        "limits": [],
        "interactive": False,
        "samples": [{"input": "1 2\n", "output": "3\n", "explanation": None}],
        "interactions": [],
    }
    base.update(data)
    return RenderJobSpec(RenderTemplate.PROBLEM, markdown="Statement", data=base)


def test_problem_page_escapes_data_and_keeps_samples_verbatim() -> None:
    html = build_page(_problem_spec(samples=[{"input": "<x>\n", "output": "&\n", "explanation": None}]))

    assert "Soma &lt;b&gt;" in html
    assert "<pre>&lt;x&gt;\n</pre>" in html
    assert "<pre>&amp;\n</pre>" in html
    assert 'fill="#1a2b3c"' in html


def test_problem_page_drops_an_invalid_colour() -> None:
    html = build_page(_problem_spec(color='red" onload="alert(1)'))
    assert "<circle" not in html
    assert "onload" not in html


def test_problem_page_outlines_the_colour_dot() -> None:
    html = build_page(_problem_spec(color="#FFFFFF"))
    assert 'fill="#FFFFFF" stroke="#000"' in html


def test_problem_page_embeds_its_figure_inline() -> None:
    spec = RenderJobSpec(
        RenderTemplate.PROBLEM,
        data={**_problem_spec().data, "image": {"name": "figure.png", "caption": "Fig <1>"}},
        images={"figure.png": b"\x89PNG"},
    )
    html = build_page(spec)
    assert 'src="data:image/png;base64,iVBORw=="' in html
    assert "Fig &lt;1&gt;" in html


def test_problem_page_renders_interactions_with_the_shared_transcript() -> None:
    transcript = {"lines": [{"dir": "validator", "line": "10"}, {"dir": "user", "line": "5"}], "truncated": False}
    html = build_page(
        _problem_spec(interactive=True, samples=[], interactions=[{"ordinal": 1, "transcript": transcript}])
    )
    assert "noca-transcript-table" in html
    assert "Sample interaction 1" in html
    assert "Sample input" not in html


@pytest.mark.parametrize(
    ("samples", "stacked"),
    [
        ([{"input": "x" * 44 + "\n", "output": "1\n"}], False),
        ([{"input": "x" * 45 + "\n", "output": "1\n"}], True),
        ([{"input": "1\n", "output": "y" * 45}], True),
        ([{"input": "\t" * 6 + "abc", "output": "1\n"}], True),
        ([{"input": "1\n", "output": "1\n"}, {"input": "z" * 80, "output": "2\n"}], True),
        ([], False),
        (None, False),
    ],
)
def test_samples_stack_when_a_line_would_not_fit_one_column(samples: object, stacked: bool) -> None:
    assert samples_need_stacking(samples) is stacked


def test_problem_page_uses_one_sample_layout_per_problem() -> None:
    side = build_page(_problem_spec())
    stacked = build_page(_problem_spec(samples=[{"input": "1\n", "output": "1\n"}, {"input": "w" * 60, "output": ""}]))

    assert "noca-print-sample-table" in side and "noca-print-sample-stacked" not in side
    assert stacked.count("noca-print-sample-stacked") == 2
    assert "noca-print-sample-table" not in stacked


@pytest.mark.parametrize("wide", [False, True], ids=["side-by-side", "stacked"])
def test_an_absent_checker_reference_prints_no_output_block(wide: bool) -> None:
    """``None`` omits the Output block in both layouts; ``""`` still prints an empty one (#13)."""
    first_input = "w" * 60 if wide else "1\n"
    html = build_page(
        _problem_spec(
            samples=[
                {"input": first_input, "output": None, "explanation": None},
                {"input": "2\n", "output": "", "explanation": None},
            ]
        )
    )

    assert ("noca-print-sample-stacked" in html) is wide
    assert "Sample output 1" not in html
    assert "Sample output 2" in html
    assert "None" not in html
