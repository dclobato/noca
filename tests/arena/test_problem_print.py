#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena PDF content, asynchronous rendering, and authenticated delivery."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import valkey.asyncio as aivalkey
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.services import problem_print_service as service
from arena.services.problem_browse_service import AuthorInfo
from arena.version import APP_VERSION
from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.render_queue import RenderAttempt, dequeue_render, finish_render
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from shared.services.testcase_files import save_testcase_files, save_testcase_reference
from shared.services.valkey_service import WorkerClass, publish_worker_presence
from tests.arena.test_arena_problem_detail_routes import (
    _build_problem_detail_app,
    _create_enabled_problem,
    _create_user,
    _login_token,
)
from tests.shared.test_render_queue import _runtime

pytestmark = pytest.mark.asyncio


def _problem(**overrides: Any) -> SimpleNamespace:
    """Return a printable snapshot with one public and one secret test case."""
    values = dict(
        id="problem",
        arena_number=12,
        title="Sum <two>",
        hide_author_show_source=False,
        source="Original source",
        updated_at=datetime(2026, 9, 29, 12, tzinfo=UTC),
        collection=SimpleNamespace(name="ICPC"),
        categories=[SimpleNamespace(name="Math"), SimpleNamespace(name="Arrays")],
        validator_type=ProblemValidatorType.STANDARD,
        problem_image_base64=None,
        problem_image_mime=None,
        problem_image_caption=None,
        problem_statement="# Statement\n\nAdd $a+b$.",
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        test_cases=[
            SimpleNamespace(is_sample=False, ordinal=2, explanation="SECRET"),
            SimpleNamespace(is_sample=True, ordinal=1, explanation="Because $1+2=3$."),
        ],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


async def _spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> RenderJobSpec:
    """Build real render content while checking which filesystem samples are read."""
    from shared.services.public_sample_text import LockedPublicSamples

    problem = _problem(**overrides)

    async def fake_locked(
        _session: Any,
        *,
        domain: str,
        problem_id: str,
        testcase_dir: Path,
        **_kwargs: Any,
    ) -> LockedPublicSamples:
        assert (domain, problem_id, testcase_dir) == ("arena", "problem", tmp_path)
        if problem.validator_type is ProblemValidatorType.INTERACTIVE:
            return LockedPublicSamples(validator_type=problem.validator_type, samples=[])
        return LockedPublicSamples(
            validator_type=problem.validator_type,
            samples=[(1, "1 2\n", "3\n", "Because $1+2=3$.")],
        )

    monkeypatch.setattr(service, "load_locked_public_samples", fake_locked)
    return await service.build_problem_print_spec(
        AsyncMock(),
        problem,
        AuthorInfo("Ada <L>", "University", None, None),
        brand_name="NOCA Arena",
        testcase_dir=tmp_path,
    )


async def test_pdf_content_preserves_header_metadata_and_public_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = await _spec(tmp_path, monkeypatch)
    assert spec.template is RenderTemplate.PROBLEM
    assert spec.data["heading"] == "Problem #12: Sum <two>"
    assert spec.images == {}
    assert spec.data["author"] == "Ada <L>"
    metadata = {row["label"]: row["value"] for row in spec.data["metadata"]}
    assert metadata["Affiliation"] == "University"
    assert metadata["Collection"] == "ICPC"
    assert metadata["Categories"] == "Arrays, Math"
    assert metadata["Last updated at"] == "2026-09-29 12:00 UTC"
    assert spec.data["samples"] == [{"input": "1 2\n", "output": "3\n", "explanation": "Because $1+2=3$."}]
    assert "SECRET" not in str(spec.manifest())
    assert spec.footer_credit == f"Powered by NOCA Arena v{APP_VERSION}"
    assert spec.number_pages
    html = build_page(spec)
    assert "Sum &lt;two&gt;" in html and "Ada &lt;L&gt;" in html
    assert "noca-print-sample-table" in html
    assert "<th>Language</th>" not in html


async def test_a_checker_print_excludes_private_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real files, no stub: present, absent and empty references through the print producer (#13)."""
    from shared.services.public_sample_text import LockedPublicSamples, load_sample_texts

    for ordinal, reference in ((1, b"3\n"), (2, None), (3, b"")):
        save_testcase_files("problem", ordinal, f"in {ordinal}\n".encode(), f"public {ordinal}\n".encode(), tmp_path)
        if reference is not None:
            save_testcase_reference("problem", ordinal, reference, tmp_path)
    save_testcase_files("problem", 4, b"secret in\n", None, tmp_path)
    save_testcase_reference("problem", 4, b"zz-secret-ref\n", tmp_path)
    cases = [SimpleNamespace(is_sample=ordinal != 4, ordinal=ordinal, explanation=None) for ordinal in (4, 3, 2, 1)]

    async def fake_locked(
        _session: Any, *, domain: str, problem_id: str, testcase_dir: Path, **_kwargs: Any
    ) -> LockedPublicSamples:
        sample_pairs = [(c.ordinal, c.explanation) for c in sorted(cases, key=lambda item: item.ordinal) if c.is_sample]
        return LockedPublicSamples(
            validator_type=ProblemValidatorType.OUTPUT_CHECKER,
            samples=await load_sample_texts(problem_id, sample_pairs, testcase_dir, checker=True),
        )

    monkeypatch.setattr(service, "load_locked_public_samples", fake_locked)
    spec = await service.build_problem_print_spec(
        AsyncMock(),
        _problem(validator_type=ProblemValidatorType.OUTPUT_CHECKER, test_cases=cases),
        AuthorInfo("Ada", None, None, None),
        brand_name="NOCA Arena",
        testcase_dir=tmp_path,
    )
    assert [(sample["input"], sample["output"]) for sample in spec.data["samples"]] == [
        ("in 1\n", "public 1\n"),
        ("in 2\n", "public 2\n"),
        ("in 3\n", "public 3\n"),
    ]
    html = build_page(spec)
    assert "Sample output 1" in html and "Sample output 3" in html
    assert "Sample output 2" in html
    assert "zz-secret-ref" not in html


async def test_source_only_problem_omits_author_and_affiliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = await _spec(tmp_path, monkeypatch, hide_author_show_source=True)
    assert spec.data["author"] is None
    assert all(row["label"] != "Affiliation" for row in spec.data["metadata"])
    assert "University" not in build_page(spec)
    assert "Original source" in build_page(spec)


async def test_interactive_pdf_uses_visible_interactions_and_never_reads_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interaction = SimpleNamespace(
        ordinal=1,
        transcript={"lines": [{"dir": "user", "line": "RESPOSTA 1"}], "truncated": False},
        explanation="Final reply",
    )
    listed = AsyncMock(return_value=[interaction])
    monkeypatch.setattr(service, "list_interactions", listed)
    spec = await _spec(tmp_path, monkeypatch, validator_type=ProblemValidatorType.INTERACTIVE)
    assert spec.data["samples"] == []
    assert spec.data["interactions"][0]["transcript"] == interaction.transcript
    listed.assert_awaited_once()
    assert "Sample interaction 1" in build_page(spec)


async def test_cache_changes_when_printed_metadata_or_samples_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = await _spec(tmp_path, monkeypatch)
    renamed = await _spec(tmp_path, monkeypatch, title="New title")
    retagged = await _spec(tmp_path, monkeypatch, categories=[])
    moved = await _spec(tmp_path, monkeypatch, collection=None)
    revised = await _spec(tmp_path, monkeypatch, problem_statement="New statement")
    assert len({spec.render_hash for spec in [original, renamed, retagged, moved, revised]}) == 5


async def test_cached_pdf_does_not_need_valkey(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = await _spec(tmp_path, monkeypatch)
    spool = RenderSpool(tmp_path)
    cached = spool.publish_pdf(spec.render_hash, b"cached PDF")
    enqueue = AsyncMock()
    monkeypatch.setattr("shared.services.render_pdf.enqueue_render", enqueue)
    assert await service.ensure_problem_pdf(AsyncMock(), spool, spec, ttl_seconds=30) == cached
    enqueue.assert_not_awaited()


async def test_concurrent_waiters_share_one_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey_client: aivalkey.Valkey
) -> None:
    spec = await _spec(tmp_path, monkeypatch)
    spool = RenderSpool(tmp_path)
    runtime = _runtime(valkey_client)
    await publish_worker_presence(
        runtime,
        worker_class=WorkerClass.RENDERER,
        worker_id="renderer-test",
        started_at=datetime.now(UTC),
        ttl_seconds=60,
    )
    tasks = [asyncio.create_task(service.ensure_problem_pdf(runtime, spool, spec, ttl_seconds=30)) for _ in range(2)]
    try:
        async with asyncio.timeout(5):
            entry = None
            while entry is None:
                entry = await dequeue_render(runtime)
                await asyncio.sleep(0.01)
            attempt = RenderAttempt.parse(entry)
            assert attempt is not None
            # Give both callers a chance to reach the existing pending marker.
            await asyncio.sleep(0.05)
            assert await dequeue_render(runtime) is None
            assert spool.load_job(spec.render_hash).data == spec.data
            cached = spool.publish_pdf(spec.render_hash, b"rendered PDF")
            await finish_render(runtime, attempt, error=None, error_ttl_seconds=60)
            assert await asyncio.gather(*tasks) == [cached, cached]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("failure", ["queue", "renderer", "timeout"])
async def test_render_failures_are_bounded_and_do_not_expose_worker_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    spec = await _spec(tmp_path, monkeypatch)
    runtime = AsyncMock()
    runtime.hgetall.return_value = {"renderer-test": "seen"}
    runtime.mget.return_value = ["live"]
    runtime.eval.return_value = None if failure == "queue" else 1
    runtime.get.return_value = "private /worker/path error" if failure == "renderer" else None
    with pytest.raises(service.ProblemPrintError) as caught:
        await service.ensure_problem_pdf(runtime, RenderSpool(tmp_path), spec, ttl_seconds=0.05)
    assert "private /worker/path" not in str(caught.value)


async def test_real_arena_pdf_renders_metadata_markdown_and_booklet_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = await _spec(tmp_path, monkeypatch)
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=5)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    try:
        pdf = _with_footer(await printer.print_page(build_page(spec)), spec)
    finally:
        await printer.stop()
    reader = PdfReader(io.BytesIO(pdf))
    text = "\n".join(page.extract_text() for page in reader.pages)
    for expected in [
        f"Powered by NOCA Arena v{APP_VERSION}",
        "Problem #12: Sum <two>",
        "Ada <L>",
        "University",
        "Collection: ICPC",
        "Categories: Arrays, Math",
        "2026-09-29 12:00 UTC",
        "Statement",
        "Sample input 1",
        "Sample output 1",
    ]:
        assert expected in text
    assert "$a+b$" not in text and "$1+2=3$" not in text
    assert not reader.pages[0].images
    box = reader.pages[0].mediabox
    assert (round(float(box.width)), round(float(box.height))) == (595, 842)


@pytest.mark.parametrize("scenario", ["ready", "disabled", "missing", "unconfigured", "failure", "spool_error"])
async def test_print_route_authorizes_before_rendering_and_serves_inline_pdf(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    import arena.routes.problem_print as route

    app = _build_problem_detail_app(session)
    author = await _create_user(
        session, name="Print Author", email="print-author@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _create_enabled_problem(session, author, title="Printable Problem")
    number = problem.arena_number
    if scenario == "disabled":
        problem.enabled = False
        await session.commit()
        viewer = await _create_user(
            session, name="Student", email="print-student@test.example", role=ArenaRole.ARENA_USER
        )
    else:
        viewer = author
    if scenario == "missing":
        number += 1000
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    pdf_path = tmp_path / "print.pdf"
    pdf_path.write_bytes(b"%PDF-print-test")
    ensure = AsyncMock(return_value=pdf_path)
    if scenario == "failure":
        ensure.side_effect = service.ProblemPrintError("Temporarily unavailable")
    if scenario == "spool_error":
        ensure.side_effect = FileNotFoundError("/data/render_spool/jobs")
    monkeypatch.setattr(route, "ensure_problem_pdf", ensure)
    app.state.valkey_runtime = AsyncMock()
    token = _login_token(app, viewer)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", cookies={"arena_access_token": token}
    ) as client:
        response = await client.get(f"/problems/{number}/print")
    expected = {
        "ready": 200,
        "disabled": 404,
        "missing": 404,
        "unconfigured": 503,
        "failure": 503,
        "spool_error": 503,
    }[scenario]
    assert response.status_code == expected
    if scenario == "ready":
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith("inline;")
        assert response.headers["cache-control"] == "private, no-store"
        assert response.content == b"%PDF-print-test"
        ensure.assert_awaited_once()
    elif scenario in ("failure", "spool_error"):
        assert response.headers["retry-after"] == "5"
        # Both failures must reach the log: the viewer only sees a short 503.
        assert any(record.name == "arena.routes.problem_print" for record in caplog.records)
        if scenario == "spool_error":
            assert response.json()["detail"] == "The problem PDF is temporarily unavailable."
            assert "/data/render_spool/jobs" not in response.text
    else:
        ensure.assert_not_awaited()
