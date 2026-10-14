#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Printable solution evolution (#299): job content, real PDF, and delivery.

Covers arena.services.submission_evolution_print_service, the renderer's
``submission_evolution`` template, and
GET /classes/{class_id}/problem-sets/{set_id}/report/student/{user_id}/problems/{problem_id}/evolution/print.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.services import submission_evolution_print_service as service
from arena.services.arena_submission_evolution_service import SubmissionEvolution, build_attempts
from arena.services.source_evolution_diff import MAX_DIFF_SOURCE_BYTES
from arena.version import APP_VERSION
from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from tests.arena.test_arena_submission_evolution import _app, _client, _scene, _submit

pytestmark = pytest.mark.asyncio

_T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def _row(index: int, source: str, *, verdict: str | None = "WA", language: str = "c", feedback: bool = False) -> Any:
    return SimpleNamespace(
        id=f"submission-{index}",
        created_at=_T0.replace(minute=index),
        source_code=source,
        language_id=language,
        language_name=language.upper(),
        judgment_status="DONE" if verdict else "QUEUED",
        final_verdict=verdict,
        has_feedback=feedback,
    )


def _evolution(*rows: Any) -> SubmissionEvolution:
    return SubmissionEvolution(
        problem_set_name="Week <1>",
        problem_id="problem",
        arena_number=12,
        problem_title="Sum <two>",
        attempts=build_attempts(list(rows)),
    )


def _spec(evolution: SubmissionEvolution, *, zone: str = "UTC") -> RenderJobSpec:
    return service.build_evolution_print_spec(
        evolution,
        student_name="Ada <L>",
        class_name="Class & Co",
        brand_name="NOCA Arena",
        format_time=lambda moment: f"{moment:%Y-%m-%d %H:%M:%S} {zone}",
    )


async def test_job_carries_the_attempts_marks_and_notes() -> None:
    spec = _spec(
        _evolution(
            _row(0, "a\nb\nc\n", feedback=True),
            _row(1, "a\nB\nc\n", verdict=None),
            _row(2, "a\nc\nd\n", language="py"),
            _row(3, "a\nc\nd\n", verdict="AC", language="py"),
        )
    )

    assert spec.template is RenderTemplate.SUBMISSION_EVOLUTION
    assert spec.fields == {"title": "NOCA Arena - Ada <L> - Problem #12: Sum <two>"}
    assert spec.footer_credit == f"Powered by NOCA Arena v{APP_VERSION}"
    assert spec.number_pages is True
    assert {key: spec.data[key] for key in ("heading", "student", "problem_set", "class")} == {
        "heading": "Problem #12: Sum <two>",
        "student": "Ada <L>",
        "problem_set": "Week <1>",
        "class": "Class & Co",
    }
    first, pending, changed, same = spec.data["attempts"]
    assert (first["number"], first["verdict"], first["feedback"], first["submitted"]) == (
        1,
        "WA",
        "given",
        "2026-03-01 12:00:00 UTC",
    )
    assert first["notes"] == ["Initial version: there is no earlier attempt to compare with."]
    assert [(row["kind"], row["number"], row["text"]) for row in first["rows"]] == [
        ("same", 1, "a"),
        ("same", 2, "b"),
        ("same", 3, "c"),
    ]
    assert (pending["verdict"], pending["evaluated"], pending["feedback"]) == (None, False, None)
    assert pending["notes"] == ["This attempt has no completed evaluation, so it is shown without a comparison."]
    # Compared with attempt 1, the previous evaluated one, not with the pending attempt 2.
    assert changed["notes"] == [
        "Language changed from C (attempt 2) to PY. The comparison below is textual only.",
        "Compared with attempt 1: 1 line added or changed, 1 line removed.",
    ]
    assert [(row["kind"], row["number"], row["text"]) for row in changed["rows"]] == [
        ("same", 1, "a"),
        ("label", None, "Removed from attempt 1 (its line 2)"),
        ("removed", None, "b"),
        ("same", 2, "c"),
        ("added", 3, "d"),
    ]
    assert changed["feedback"] == "none"
    assert same["notes"] == ["No changes in the code since attempt 3."]
    assert same["feedback"] is None


async def test_job_reports_unavailable_comparisons_and_the_final_line_break() -> None:
    large = "x" * (MAX_DIFF_SOURCE_BYTES + 1)
    attempts = _spec(_evolution(_row(0, "a\n"), _row(1, "a"), _row(2, large), _row(3, "a\r"))).data["attempts"]

    assert attempts[1]["notes"] == [
        "Compared with attempt 1: 0 lines added or changed, 0 lines removed.",
        "The line break at the end of the file was removed since attempt 1.",
    ]
    assert attempts[2]["notes"] == [
        "No comparison with attempt 2: one of the two source codes is larger than 32 KiB. The full code is shown below."
    ]
    assert [row["kind"] for row in attempts[2]["rows"]] == ["same"]
    assert attempts[3]["notes"][0].startswith("No comparison with attempt 3:")


async def test_cache_key_follows_the_content_and_the_viewer_time_zone() -> None:
    rows = (_row(0, "a\n"), _row(1, "b\n"))
    assert _spec(_evolution(*rows)).render_hash == _spec(_evolution(*rows)).render_hash
    assert _spec(_evolution(*rows)).render_hash != _spec(_evolution(rows[0], _row(1, "c\n"))).render_hash
    assert _spec(_evolution(*rows)).render_hash != _spec(_evolution(*rows), zone="BRT").render_hash


async def test_real_pdf_keeps_every_line_wraps_long_ones_and_escapes_markup(tmp_path: Path) -> None:
    long_line = "LONG-START " + "wide_identifier_" * 30 + " LONG-END"
    first = "\n".join(f"line_{index:03d}();" for index in range(150)) + "\n"
    second = first.replace("line_075();", "<script>alert(1)</script>").replace("line_100();\n", "") + long_line + "\n"
    spec = _spec(_evolution(_row(0, first), _row(1, second, verdict="AC")))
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
    texts = [page.extract_text() for page in reader.pages]
    text = "\n".join(texts)
    assert len(texts) > 1
    assert all(
        (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == (595, 842) for page in reader.pages
    )
    assert all(f"Powered by NOCA Arena v{APP_VERSION}" in page for page in texts)
    for expected in [
        "Ada <L>",
        "Problem #12: Sum <two>",
        "Week <1> - Class & Co",
        "2 attempts, oldest first",
        "Attempt 1",
        "Attempt 2",
        "Submitted 2026-03-01 12:01:00 UTC",
        "Compared with attempt 1: 2 lines added or changed, 2 lines removed.",
        "Removed from attempt 1 (its line 76)",
        "<script>alert(1)</script>",
        "LONG-START",
        "LONG-END",
    ]:
        assert expected in text, expected
    # Every line of both attempts is printed: unchanged ones twice, removed ones twice
    # (in attempt 1 and as a removed line of attempt 2).
    # The header leads with the student, then the problem, then the set and class.
    assert texts[0].index("Ada <L>") < texts[0].index("Problem #12") < texts[0].index("Week <1> - Class & Co")
    assert "Solution evolution" not in text
    assert text.count("line_000();") == 2
    assert text.count("line_075();") == 2
    assert text.count("line_100();") == 2
    assert text.count("line_149();") == 2


async def test_evolution_page_links_to_its_pdf_only_when_there_are_attempts(session: AsyncSession) -> None:
    scene = await _scene(session)
    async with _client(_app(session), scene.teacher) as client:
        empty = await client.get(scene.url())
        await _submit(session, scene, "v1")
        filled = await client.get(scene.url())

    link = f'href="http://test{scene.url()}/print"'
    assert link not in empty.text
    assert link in filled.text


@pytest.mark.parametrize(
    "scenario", ["ready", "admin", "student", "other_class", "unconfigured", "failure", "spool_error"]
)
async def test_print_route_authorizes_before_rendering_and_serves_inline_pdf(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    import arena.routes.problem_sets_evolution as route

    scene = await _scene(session)
    await _submit(session, scene, "print('v1')\n")
    await _submit(session, scene, "print('v2')\n", minute=5)
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    pdf_path = tmp_path / "print.pdf"
    pdf_path.write_bytes(b"%PDF-evolution-test")
    ensure = AsyncMock(return_value=pdf_path)
    if scenario == "failure":
        ensure.side_effect = service.EvolutionPrintError("Temporarily unavailable")
    if scenario == "spool_error":
        ensure.side_effect = FileNotFoundError("/data/render_spool/jobs")
    monkeypatch.setattr(route, "ensure_evolution_pdf", ensure)
    viewer = {"admin": scene.admin, "student": scene.student}.get(scenario, scene.teacher)
    url = scene.url(class_id="00000000-0000-0000-0000-000000000000") if scenario == "other_class" else scene.url()

    async with _client(_app(session), viewer) as client:
        response = await client.get(f"{url}/print")

    expected = {
        "ready": 200,
        "admin": 200,
        "student": 403,
        "other_class": 404,
        "unconfigured": 503,
        "failure": 503,
        "spool_error": 503,
    }[scenario]
    assert response.status_code == expected
    if expected == 200:
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith("inline;")
        assert response.headers["cache-control"] == "private, no-store"
        assert response.content == b"%PDF-evolution-test"
        spec = ensure.await_args.args[2]
        assert [attempt["number"] for attempt in spec.data["attempts"]] == [1, 2]
        assert spec.data["attempts"][1]["rows"][-1] == {"kind": "added", "number": 1, "text": "print('v2')"}
    elif expected in (403, 404) or scenario == "unconfigured":
        ensure.assert_not_awaited()
    else:
        assert response.headers["retry-after"] == "5"
        # Both failures must reach the log: the viewer only sees a short 503.
        assert any(record.name == "arena.routes.problem_sets_evolution" for record in caplog.records)
        if scenario == "spool_error":
            assert response.json()["detail"] == "The solution evolution PDF is temporarily unavailable."


async def test_print_route_redirects_guests_to_login(session: AsyncSession) -> None:
    from httpx import ASGITransport, AsyncClient

    scene = await _scene(session)
    async with AsyncClient(transport=ASGITransport(app=_app(session)), base_url="http://test") as client:
        response = await client.get(f"{scene.url()}/print")

    assert response.status_code in (302, 303, 307)
    assert "/login" in response.headers["location"]
