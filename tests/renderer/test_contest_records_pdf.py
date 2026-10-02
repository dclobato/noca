#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Real Chromium pagination for long clarification text and complete run tables."""

import io
from pathlib import Path

import pytest
from pypdf import PdfReader

from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["clarifications", "submissions"])
async def test_record_pdf_paginates_without_losing_text_or_rows(kind: str, tmp_path: Path) -> None:
    if kind == "clarifications":
        rows = [
            {
                "id": "clarification-sentinel",
                "announcement": False,
                "time": "1:01",
                "author": "Team <one>",
                "problem": "A — Problem",
                "question": "\n".join(f"QUESTION-LINE-{i:03d}" for i in range(100)),
                "answer": "\n".join(f"ANSWER-LINE-{i:03d}" for i in range(100)),
                "answered_by": "Judge <one>",
                "answered_time": "2:01",
                "hidden": True,
                "public": False,
            }
        ]
        sentinels = [f"{prefix}-LINE-{i:03d}" for prefix in ("QUESTION", "ANSWER") for i in range(100)]
    else:
        rows = [
            {
                "id": f"run-{i:03d}",
                "time": "1:01",
                "problem": "A — Problem",
                "language": "Python 3.14",
                "team": f"Team {i:03d}",
                "status": "DONE",
                "autojudge": "AC",
                "judge1": "AC · Judge One",
                "judge2": "AC · Judge Two",
                "chief": "WA · Chief (override)",
                "final": "WA",
            }
            for i in range(80)
        ]
        sentinels = [f"run-{i:03d}" for i in range(80)]
    spec = RenderJobSpec(
        RenderTemplate.CONTEST_RECORDS,
        fields={"title": f"Example — {kind}"},
        data={"kind": kind, "rows": rows},
        footer_credit="Powered by NOCA",
        number_pages=True,
    )
    spool = RenderSpool(tmp_path)
    assert spool.load_job(spool.materialize(spec)).render_hash == spec.render_hash
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    try:
        pdf = _with_footer(await printer.print_page(build_page(spec)), spec)
    finally:
        await printer.stop()
    (tmp_path / f"{kind}.pdf").write_bytes(pdf)
    reader = PdfReader(io.BytesIO(pdf), strict=True)
    texts = [page.extract_text() for page in reader.pages]
    assert len(texts) > 1
    text = "\n".join(texts)
    for sentinel in sentinels:
        assert text.count(sentinel) == 1, f"Missing or repeated record: {sentinel}"
    geometry = (595, 842) if kind == "clarifications" else (842, 595)
    assert all(
        (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == geometry for page in reader.pages
    )
    assert all("Powered by NOCA" in page for page in texts)
    assert "Generated" in texts[0] and "UTC" in texts[0]
    if kind == "submissions":
        assert all("Run ID" in page and "Chief judge" in page for page in texts)
    else:
        assert "Private" in text and "Hidden" in text and "Team <one>" in text and "Judge <one>" in text
