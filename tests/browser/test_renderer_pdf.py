#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""End-to-end print through a real headless Chromium (#19, #269).

Needs the Playwright Chromium build (``uv run playwright install chromium``);
skipped where it cannot launch. The sandbox is disabled here because many
development hosts cannot start it; production runs it (see docs/CONFIG.md).

Contract: the shared Markdown pipeline runs (KaTeX output reaches the PDF), a
remote image never reaches the network, and the result is A4.
"""

from __future__ import annotations

import io

import pytest
from pypdf import PdfReader

from renderer.browser import PdfPrinter, RenderError
from renderer.page import build_page
from shared.services.render_spool import RenderJobSpec, RenderTemplate

pytestmark = pytest.mark.asyncio

A4_POINTS = (595, 842)


@pytest.fixture
async def printer():  # noqa: ANN201 - async fixture
    instance = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=2)
    try:
        await instance.start()
    except Exception as exc:  # noqa: BLE001 - any launch failure means no usable Chromium here
        await instance.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    yield instance
    await instance.stop()


async def test_markdown_pipeline_runs_and_output_is_a4(printer: PdfPrinter) -> None:
    markdown = "# Contest rules\n\n| a | b |\n| --- | --- |\n| 1 | $x^2$ |\n\n![leak](http://10.0.0.5/leak.png)\n"

    pdf = await printer.print_page(build_page(RenderJobSpec(RenderTemplate.DOCUMENT, markdown=markdown)))

    reader = PdfReader(io.BytesIO(pdf))
    box = reader.pages[0].mediabox
    assert (round(float(box.width)), round(float(box.height))) == A4_POINTS
    text = reader.pages[0].extract_text()
    assert "Contest rules" in text
    assert "$x^2$" not in text  # KaTeX replaced the delimiters


async def test_page_ceiling_is_enforced(printer: PdfPrinter) -> None:
    markdown = "\n\n".join(f"# Page {index}\n\n" + "text " * 800 for index in range(6))

    with pytest.raises(RenderError, match="limit is 2"):
        await printer.print_page(build_page(RenderJobSpec(RenderTemplate.DOCUMENT, markdown=markdown)))


async def test_an_unclosed_fence_in_the_statement_cannot_swallow_the_samples(printer: PdfPrinter) -> None:
    data = {
        "label": "A",
        "title": "Fence",
        "statement": "markdown",
        "samples": [{"input": "1 2\n", "output": "3\n", "explanation": "Because $1+2=3$"}],
    }
    spec = RenderJobSpec(RenderTemplate.PROBLEM, markdown="Statement\n\n```\nnever closed", data=data)

    pdf = await printer.print_page(build_page(spec))

    text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert "Sample input 1" in text
    assert "Sample output 1" in text
    assert "$1+2=3$" not in text  # the explanation went through KaTeX


async def test_a_sample_moves_to_the_next_page_rather_than_splitting() -> None:
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=5)
    try:
        await printer.start()
    except Exception as exc:  # noqa: BLE001 - no usable Chromium here
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    statement = "\n\n".join(f"Paragraph {index}: " + "word " * 40 for index in range(9))
    tall = "".join(f"line {index}\n" for index in range(18))
    data = {"label": "A", "title": "Break", "statement": "markdown", "samples": [{"input": tall, "output": "ok\n"}]}
    try:
        pdf = await printer.print_page(build_page(RenderJobSpec(RenderTemplate.PROBLEM, markdown=statement, data=data)))
    finally:
        await printer.stop()

    pages = [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]
    holding = [index for index, text in enumerate(pages) if "line 0" in text or "line 17" in text]
    assert len(holding) == 1, "the sample was split across pages"
    assert "Sample input 1" in pages[holding[0]]
    assert holding[0] > 0, "the fixture no longer forces a page break"


@pytest.mark.parametrize("line_count", [20, 80])
async def test_interaction_transcripts_print_every_row(line_count: int) -> None:
    """Print scroll-sized and multi-page transcripts without losing protocol lines."""
    lines = [
        {"dir": "user" if index % 2 else "validator", "line": f"protocol-row-{index:03d}"}
        for index in range(line_count)
    ]
    lines[-1]["line"] = "RESPOSTA 1"
    data = {
        "label": "E",
        "title": "Interaction",
        "statement": "markdown",
        "interactive": True,
        "interactions": [
            {"transcript": {"lines": lines, "truncated": False}, "explanation": "Explanation after the final reply."}
        ],
    }
    statement = "\n\n".join(f"Paragraph {index}: " + "word " * 40 for index in range(9))
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=5)
    try:
        await printer.start()
    except Exception as exc:  # noqa: BLE001 - no usable Chromium here
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    try:
        pdf = await printer.print_page(build_page(RenderJobSpec(RenderTemplate.PROBLEM, markdown=statement, data=data)))
    finally:
        await printer.stop()

    pages = [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]
    text = "\n".join(pages)
    for entry in lines:
        assert text.count(entry["line"]) == 1, f"protocol line missing or repeated: {entry['line']}"
    assert text.index("RESPOSTA 1") < text.index("Explanation after the final reply.")
    holding = [index for index, page in enumerate(pages) if "protocol-row-" in page or "RESPOSTA 1" in page]
    if line_count == 20:
        assert len(holding) == 1, "a transcript shorter than a page must stay together"
        assert "Sample interaction 1" in pages[holding[0]]
        assert holding[0] > 0, "the fixture no longer forces a page break"
    else:
        assert len(holding) > 1, "a transcript taller than a page must flow onto subsequent pages"
