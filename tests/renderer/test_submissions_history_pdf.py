#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Flowing history PDFs retain all records, absolute review links, and long text."""

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from renderer.browser import PdfPrinter, RenderError
from renderer.page import build_page
from renderer.worker import _with_footer
from web.services.submissions_history_report import submissions_history_spec


async def test_history_pdf_exceeds_normal_page_ceiling_without_truncating(tmp_path: Path) -> None:
    """The history template alone opts out of the page cap, preserving timeout."""
    judgment = {
        "id": "judgment",
        "created": "00:01:00 (1 minute) - 2026-10-31 12:00:00 UTC",
        "finished": "Not recorded",
        "status": "SUPERSEDED",
        "historical_failure": True,
        "autojudge": "WA",
        "final": "WA",
        "hold": None,
        "operational_reason": "worker_crashed",
        "attempt_count": 2,
        "retry_not_before": "Not recorded",
        "error": "Validator failed",
        "compile_log": "<script>unsafe()</script>\n" + "Log line\n" * 80 + " [truncated]",
        "events": [
            {
                "status": "QUEUED",
                "kind": "auto",
                "time": "00:12:56 (12 minutes) - 2026-09-26 16:12:56 UTC",
                "actor_display": "Judge <one>",
                "reason": "Submission queued",
                "verdict": None,
            },
            {
                "status": "DONE",
                "kind": "auto",
                "time": "00:13:01 (13 minutes) - 2026-09-26 16:13:01 UTC",
                "actor_display": None,
                "reason": "Judging finished",
                "verdict": "AC",
            },
            {
                "status": "QUEUED",
                "kind": "rejudge",
                "time": "843:04:28 (50584 minutes) - 2026-10-31 19:04:28 UTC",
                "actor_display": "uberadmin",
                "actor_type": "uberadmin",
                "actor_role": "UBERADMIN",
                "reason": "Ativos colocados no lugar",
                "verdict": None,
                "request_origin": "individual",
                "related_judgment_id": "a557ea7c-074d-44b9-bd36-611efc1f1b1f",
                "judgment_id": "e8ffda44-8475-44d3-8075-9577b5cdf253",
                "source_batch_id": None,
                "recovery_batch_id": None,
            },
        ],
        "dispatches": [
            {
                "id": "da1e4427-229f-4da8-b008-883fd791b972",
                "worker": "JuizDevelopment",
                "state": "completed",
                "end_reason": "verdict",
                "result": "WA",
                "last_case": {"ordinal": 10, "attempt": 1, "verdict": "WA", "failure": "N/A"},
                "queued": "843:04:28 (50584 minutes) - 2026-10-31 19:04:28 UTC",
                "started": "843:04:28 (50584 minutes) - 2026-10-31 19:04:28 UTC",
                "finished": "843:04:32 (50584 minutes) - 2026-10-31 19:04:32 UTC",
                "queue_time": "00:00:00 (0 minutes)",
                "execution_time": "00:00:03 (0 minutes)",
            },
            {
                "id": "interrupted-dispatch",
                "worker": "worker-2",
                "state": "abandoned",
                "end_reason": "superseded",
                "result": "Not recorded",
                "last_case": None,
                "queued": "Not recorded",
                "started": "Not recorded",
                "finished": "End time unavailable",
                "queue_time": "Unavailable",
                "execution_time": "Unavailable",
            },
        ],
        "dispatch_notice": "End time unavailable",
    }
    rows = [
        {
            "id": f"run-{number:03d}",
            "when": "00:12:55 (12 minutes) - 2026-09-26 16:12:55 UTC",
            "team": "Team <one>",
            "problem": "A - Problem",
            "language": "Python - 3.14",
            "judgments": [judgment],
        }
        for number in range(6)
    ]
    contest = SimpleNamespace(login_slug="example", contest_name="Example")
    spec = submissions_history_spec(
        contest, {"rows": rows, "totals": {"origins": {}}}, base_url="https://contest.test", brand_name="NOCA"
    )
    html = build_page(spec)
    assert "&lt;script&gt;unsafe()&lt;/script&gt;" in html
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=1)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch: {exc}")
    try:
        with pytest.raises(RenderError, match="limit is 1"):
            await printer.print_page(html)
        pdf = _with_footer(await printer.print_page(html, enforce_page_limit=False), spec)
    finally:
        await printer.stop()
    path = tmp_path / "history.pdf"
    path.write_bytes(pdf)
    reader = PdfReader(io.BytesIO(pdf))
    assert len(reader.pages) > 1
    page_texts = [page.extract_text() for page in reader.pages]
    text = "\n".join(page_texts)
    assert "Submission run-" not in page_texts[0]
    assert all(page.count("Submission run-") <= 1 for page in page_texts)
    assert "12.916666666666666" not in text
    assert text.count("00:12:55 (12 minutes)") == 6
    assert "12.92 min" not in text
    assert "2026-09-26 16:12:55 UTC" in text
    assert "All calendar times" not in text and "Open full submission review" not in text
    assert "(Status: SUPERSEDED)" in text
    assert "AutoJudge verdict:" in text and "Final verdict....:" in text
    assert "Author...:" in text and "Reason...:" in text and "Verdict..:" in text
    assert all(
        label in text
        for label in [
            "Author...........:",
            "Reason...........:",
            "Origin...........:",
            "Previous judgment:",
            "New judgment.....:",
        ]
    )
    assert "DONE (auto) -" in " ".join(text.split())
    assert "Completed - verdict - WA" in " ".join(text.split())
    assert "10, attempt 1 - Result: WA - Failure: N/A" in " ".join(text.split())
    assert "843:04:28 (50584 minutes) - 2026-10-31 19:04:28 UTC" in " ".join(text.split())
    assert all(
        label in text
        for label in [
            "Worker....:",
            "State.....:",
            "Last case.:",
            "Queued....:",
            "Started...:",
            "Finished..:",
            "Queue wait:",
        ]
    )
    assert "minutos" not in text
    assert "A - Problem" in text and "Python - 3.14" in text
    assert text.count("[truncated]") == 6
    assert "Team <one>" in text and "End time unavailable" in text
    for number in range(6):
        heading = f"Submission run-{number:03d}"
        assert text.count(heading) == 1
        assert next(page for page in page_texts if heading in page).lstrip().startswith(heading)
    links = [
        str(annotation.get_object().get("/A", {}).get("/URI", ""))
        for page in reader.pages
        for annotation in page.get("/Annots", [])
    ]
    assert all(f"https://contest.test/c/example/submissions/run-{number:03d}/review" in links for number in range(6))
    print(f"History preview: {path}")
