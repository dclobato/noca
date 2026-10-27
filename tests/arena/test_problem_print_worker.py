#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""HTTP to spool to Valkey to Chromium to inline Arena PDF, without mocks."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
import valkey.asyncio as aivalkey
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.services.admin_problem_tc_service import create_testcase
from renderer.browser import PdfPrinter
from renderer.worker import JobOutcome, process_job
from shared.enumerations import ArenaRole
from shared.services import render_pdf
from shared.services.render_queue import RenderAttempt, dequeue_render, marker_key
from shared.services.render_spool import RenderSpool
from shared.services.valkey_service import WorkerClass, publish_worker_presence
from tests.arena.test_arena_problem_detail_routes import (
    _build_problem_detail_app,
    _create_enabled_problem,
    _create_user,
    _login_token,
)
from tests.shared.test_render_queue import _runtime


@pytest.mark.asyncio
async def test_print_request_receives_real_worker_pdf_and_reuses_it(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey_client: aivalkey.Valkey
) -> None:
    """Queue real problem content, print it, and reuse the verified PDF on repeat."""
    app = _build_problem_detail_app(session)
    author = await _create_user(
        session, name="Worker Author", email="worker-author@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _create_enabled_problem(session, author, title="Worker Sum")
    problem.problem_statement = "# Sum\n\nAdd $a+b$."
    _case, write_files = await create_testcase(
        session,
        problem,
        input_content="1 2\n",
        output_content="3\n",
        is_sample=True,
        explanation="Because $1+2=3$.",
        testcase_dir=settings.PROBLEM_TESTCASE_DIR,
    )
    await session.commit()
    write_files()
    number = problem.arena_number
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    runtime = _runtime(valkey_client)
    app.state.valkey_runtime = runtime
    await publish_worker_presence(
        runtime,
        worker_class=WorkerClass.RENDERER,
        worker_id="renderer-test",
        started_at=datetime.now(UTC),
        ttl_seconds=300,
    )
    spool = RenderSpool(tmp_path)
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=5)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    request_task = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            cookies={"arena_access_token": _login_token(app, author)},
        ) as client:
            request_task = asyncio.create_task(client.get(f"/problems/{number}/print"))
            async with asyncio.timeout(10):
                entry = None
                while entry is None:
                    entry = await dequeue_render(runtime)
                    if request_task.done():
                        assert not request_task.done(), request_task.result().text
                    await asyncio.sleep(0.01)
                assert await process_job(entry, runtime, spool, printer, error_ttl_seconds=60) is JobOutcome.RENDERED
                first = await request_task
            assert first.status_code == 200
            assert first.headers["content-type"] == "application/pdf"
            text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(first.content)).pages)
            for expected in [
                "NOCA Arena",
                f"Problem #{number}: Worker Sum",
                "Worker Author",
                "Sample input 1",
                "Sample output 1",
            ]:
                assert expected in text
            assert "$a+b$" not in text and "$1+2=3$" not in text
            second = await client.get(f"/problems/{number}/print")
            assert second.content == first.content
            assert await dequeue_render(runtime) is None
            assert len(list(spool.cache_dir.glob("*.pdf"))) == 1
    finally:
        if request_task is not None:
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await printer.stop()


@pytest.mark.asyncio
async def test_unfinished_job_returns_retry_response_without_shortening_queue_deadline(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valkey_client: aivalkey.Valkey
) -> None:
    """Bound the HTTP wait, retain the queued attempt, and serve its eventual PDF."""
    app = _build_problem_detail_app(session)
    author = await _create_user(
        session, name="Waiting Author", email="waiting-author@test.example", role=ArenaRole.ARENA_JUDGE
    )
    problem = await _create_enabled_problem(session, author, title="Waiting Problem")
    number = problem.arena_number
    token = _login_token(app, author)
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr(settings, "RENDER_JOB_TTL_SECONDS", 300)
    monkeypatch.setattr(render_pdf, "_MAX_WAIT_SECONDS", 0.2)
    runtime = _runtime(valkey_client)
    app.state.valkey_runtime = runtime
    await publish_worker_presence(
        runtime,
        worker_class=WorkerClass.RENDERER,
        worker_id="renderer-test",
        started_at=datetime.now(UTC),
        ttl_seconds=300,
    )
    spool = RenderSpool(tmp_path)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": token},
    ) as client:
        # No worker processes the queue. A small HTTP cap must still end the request.
        async with asyncio.timeout(3):
            response = await client.get(f"/problems/{number}/print")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "5"
        assert response.json()["detail"] == ("The problem PDF is still being generated. Please try again shortly.")
        entry = await dequeue_render(runtime)
        assert entry is not None
        attempt = RenderAttempt.parse(entry)
        assert attempt is not None
        assert 295 <= await valkey_client.ttl(marker_key(attempt.render_hash)) <= 300
        assert spool.load_job(attempt.render_hash).data["title"] == "Waiting Problem"

        # Another HTTP wait shares the pending attempt rather than enqueuing a duplicate.
        async with asyncio.timeout(3):
            retry = await client.get(f"/problems/{number}/print")
        assert retry.status_code == 503
        assert await dequeue_render(runtime) is None
        pdf = b"%PDF-completed-after-http-timeout"
        spool.publish_pdf(attempt.render_hash, pdf)
        ready = await client.get(f"/problems/{number}/print")
        assert ready.status_code == 200
        assert ready.content == pdf
        assert await dequeue_render(runtime) is None
