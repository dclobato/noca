#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The contest events print template, and why an older renderer can never mis-render it (#391)."""

import io
import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.services.render_spool import JOB_MANIFEST_NAME, RenderJobSpec, RenderSpool, RenderSpoolError, RenderTemplate


def _spec(rows: int) -> RenderJobSpec:
    return RenderJobSpec(
        RenderTemplate.CONTEST_EVENTS,
        fields={"title": "Example — Contest events", "filters": "All events", "layout_version": "1"},
        data={
            "rows": [
                {
                    "id": f"event-{index:03d}",
                    "time": "00:42:07",
                    "minutes": 42,
                    "kind": "VERDICT_OVERRIDE",
                    "kind_label": "Verdict override",
                    "actor": "Chief <judge>",
                    "problem": "A — Problem",
                    "team": "Team <one>",
                    "category": None,
                    "reason": f"EVENT-REASON-{index:03d}",
                    "summary": "WA → AC",
                    "staff_only": True,
                    "caused_by_id": None,
                }
                for index in range(rows)
            ]
        },
        footer_credit="Powered by NOCA",
        number_pages=True,
    )


def test_page_escapes_and_marks_staff_rows() -> None:
    html = build_page(_spec(1))
    assert "Chief &lt;judge&gt;" in html and "Team &lt;one&gt;" in html
    assert "Staff only" in html and "EVENT-REASON-000" in html
    assert "All events" in html


def test_an_unknown_template_is_refused_when_the_job_is_loaded(tmp_path: Path) -> None:
    """An older renderer that does not know a template fails the job instead of guessing a layout."""
    spool = RenderSpool(tmp_path)
    render_hash = spool.materialize(_spec(1))
    manifest_path = spool.job_dir(render_hash) / JOB_MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["template"] = "a_template_from_the_future"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(RenderSpoolError, match="invalid manifest"):
        spool.load_job(render_hash)


@pytest.mark.asyncio
async def test_real_pdf_is_landscape_and_keeps_every_row(tmp_path: Path) -> None:
    spec = _spec(60)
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
    reader = PdfReader(io.BytesIO(pdf), strict=True)
    text = "\n".join(page.extract_text() for page in reader.pages)
    for index in range(60):
        assert text.count(f"EVENT-REASON-{index:03d}") == 1
    assert all(
        (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == (842, 595) for page in reader.pages
    )
