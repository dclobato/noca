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
                "time": "00:12:55",
                "minutes": 12,
                "author": "Team <one>",
                "problem": "A — Problem",
                "question": "\n".join(f"QUESTION-LINE-{i:03d}" for i in range(100)),
                "answer": "\n".join(f"ANSWER-LINE-{i:03d}" for i in range(100)),
                "answered_by": "Judge <one>",
                "answered_time": "00:13:01",
                "answered_minutes": 13,
                "hidden": True,
                "public": False,
            }
        ]
        sentinels = [f"{prefix}-LINE-{i:03d}" for prefix in ("QUESTION", "ANSWER") for i in range(100)]
    else:
        rows = [
            {
                "id": f"run-{i:03d}-long-identifier",
                "url": f"https://contest.test/c/example/submissions/run-{i:03d}-long-identifier/review",
                "time": "00:12:55",
                "minutes": 12,
                "problem": "A",
                "language": "Python - 3.14",
                "team": f"Team {i:03d}",
                "status": "DONE",
                "autojudge": "AC",
                "judge1": "AC",
                "judge2": "N/A",
                "chief": "WA",
                "human_decisions": [{"stage": "Chief judge (override)", "verdict": "WA", "author": "Chief <one>"}],
                "final": "WA",
            }
            for i in range(80)
        ]
        sentinels = [f"run-{i:03d}-…" for i in range(80)]
    spec = RenderJobSpec(
        RenderTemplate.CONTEST_RECORDS,
        fields={"title": f"Example — {kind}"},
        data={
            "kind": kind,
            "rows": rows,
            "problems": [{"letter": "A", "title": "Problem <one>"}, {"letter": "B", "title": "Unsubmitted problem"}]
            if kind == "submissions"
            else [],
        },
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
        assert text.count(sentinel) == (2 if kind == "submissions" else 1), f"Missing or repeated record: {sentinel}"
    geometry = (595, 842) if kind == "clarifications" else (842, 595)
    assert all(
        (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == geometry for page in reader.pages
    )
    assert all("Powered by NOCA" in page for page in texts)
    assert "Generated" in texts[0] and "UTC" in texts[0]
    lines = [line.strip() for line in text.splitlines()]
    assert any("00:12:55" in line and "(12 minutes)" in lines[index + 1] for index, line in enumerate(lines[:-1]))
    if kind == "submissions":
        run_pages = [page for page in texts if any(sentinel in page for sentinel in sentinels) and "Stage" not in page]
        assert run_pages
        assert all("Submission ID" in page and "Chief judge" in " ".join(page.split()) for page in run_pages)
        assert all("AutoJudge" in page for page in run_pages)
        assert "Python - 3.14" in text and "N/A" in text and "Not applicable" not in text
        assert "Human decisions" in text and "Chief <one>" in text
        assert "Problem <one>" in texts[-1] and "Unsubmitted problem" in texts[-1]
        assert "run-000-long-identifier" not in text
        links = [
            str(annotation.get_object().get("/A", {}).get("/URI", ""))
            for page in reader.pages
            for annotation in page.get("/Annots", [])
        ]
        assert all(
            f"https://contest.test/c/example/submissions/run-{i:03d}-long-identifier/review" in links for i in range(80)
        )
    else:
        assert "00:13:01" in text and "(13 minutes)" in text
        assert "Private" in text and "Hidden" in text and "Team <one>" in text and "Judge <one>" in text
