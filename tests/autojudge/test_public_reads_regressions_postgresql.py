#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Additional PostgreSQL overlap and code-review regression tests for issue #393.

Covers:
- Warmed-cache overlap on Web export, Arena export, and Arena sample ZIP.
- Concurrent reorder overlap directly on Web ``problem_print``, Arena ``arena_problem_print``,
  and Web ``request_problem_booklet`` (including Markdown-to-PDF statement format swap under lock).
- Arena under-lock visibility revocation (``enabled = False``) across detail, exports, and PDF.
- Missing required ``.out`` on standard samples returning 409 and caching nothing.
- Interactive problem ``samples_unavailable`` notice on Web detail, Web print (503), and Arena detail.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from _snapshot_pg_helpers import backend_pid
from fastapi import HTTPException
from pypdf import PdfWriter
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_public_reads_overlap_postgresql import (
    ARENA_OTHER_ID,
    ARENA_PROB,
    CONTEST_SLUG,
    NEW_SAMPLE_IN,
    OLD_SAMPLE_IN,
    SECRET_IN,
    WEB_PROB_A,
    _collect_response_body,
    _fake_request,
    _FakeValkey,
    _load_arena_user,
    _load_web_admin_ctx,
    _load_web_ctx,
    _swap_sample_and_secret_under_lock,
    _wait_for_blocked_reader,
    _write_unresolved_journal,
    pg_env,  # noqa: F401 - pytest fixture re-export
)

import shared.services.locked_testcase_reads as locked_module
from arena.config import settings as arena_settings
from arena.main import app as arena_app
from arena.routes import problem_detail as arena_detail_route
from arena.routes import problem_downloads as arena_downloads_route
from arena.routes import problem_print as arena_print_route
from shared import db_schema
from shared.enumerations import ProblemValidatorType
from shared.services.pinned_file import PinnedFileResponse
from shared.services.problem_export_cache import export_cache_dir
from shared.services.render_spool import RenderJobSpec, RenderSpool
from shared.services.testcase_files import ARENA_TC_SUBDIR, CONTEST_TC_SUBDIR
from web.config import settings as web_settings
from web.main import app as web_app
from web.routes import contest_admin_booklet as web_booklet_route
from web.routes import contest_problems as web_problems_route

pytestmark = [pytest.mark.asyncio, pytest.mark.real_db]


def _minimal_pdf_bytes() -> bytes:
    """Return a valid single-page blank PDF."""
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _zip_all_bytes(data: bytes) -> bytes:
    """Concatenate all file payloads inside a ZIP archive."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return b"".join(zf.read(name) for name in zf.namelist())


# ---------------------------------------------------------------------------
# Warmed-cache overlap: Web export, Arena export, Arena sample ZIP
# ---------------------------------------------------------------------------


async def test_warmed_cache_archives_wait_out_concurrent_reorder_and_serve_new_generation(
    pg_env: dict[str, Any],  # noqa: F811
) -> None:
    """Warmed gen-1 archives block on writer lock and serve gen-2 after commit, never gen-1 or secrets."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        # 1. Warm all three caches at generation 1.
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            w_warm = await web_problems_route.problem_export(
                _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/export"), "A", ctx
            )
        assert OLD_SAMPLE_IN in _zip_all_bytes(await _collect_response_body(w_warm))

        async with factory() as session:
            user = await _load_arena_user(session)
            a_exp_warm = await arena_downloads_route.arena_problem_export(393, current_user=user, session=session)
            a_smp_warm = await arena_downloads_route.arena_problem_sample_testcases_zip(
                393, current_user=user, session=session
            )
        assert OLD_SAMPLE_IN in _zip_all_bytes(await _collect_response_body(a_exp_warm))
        assert OLD_SAMPLE_IN in _zip_all_bytes(await _collect_response_body(a_smp_warm))

        # 2. Web export overlap on warmed cache.
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_ctx(session)
                task = asyncio.create_task(
                    web_problems_route.problem_export(
                        _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/export"), "A", ctx
                    )
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task
        assert isinstance(resp, PinnedFileResponse)
        web_bytes = _zip_all_bytes(await _collect_response_body(resp))
        assert NEW_SAMPLE_IN in web_bytes
        assert OLD_SAMPLE_IN not in web_bytes
        assert SECRET_IN not in web_bytes

        # 3. Arena full export AND sample ZIP overlap concurrently on warmed cache.
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="arena", problem_id=ARENA_PROB, tc_root=pg_env["tc_root"]
            )
            async with factory() as s_exp, factory() as s_smp:
                pid_exp = await backend_pid(s_exp)
                pid_smp = await backend_pid(s_smp)
                u_exp = await _load_arena_user(s_exp)
                u_smp = await _load_arena_user(s_smp)
                t_exp = asyncio.create_task(
                    arena_downloads_route.arena_problem_export(393, current_user=u_exp, session=s_exp)
                )
                t_smp = asyncio.create_task(
                    arena_downloads_route.arena_problem_sample_testcases_zip(393, current_user=u_smp, session=s_smp)
                )
                await _wait_for_blocked_reader(engine, pid_exp)
                await _wait_for_blocked_reader(engine, pid_smp)
                await tx.commit()
                r_exp, r_smp = await asyncio.gather(t_exp, t_smp)

        for resp in (r_exp, r_smp):
            assert isinstance(resp, PinnedFileResponse)
            payload = _zip_all_bytes(await _collect_response_body(resp))
            assert NEW_SAMPLE_IN in payload
            assert OLD_SAMPLE_IN not in payload
            assert SECRET_IN not in payload
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


# ---------------------------------------------------------------------------
# Concurrent reorder overlap on Web print, Arena PDF print, and Web booklet
# ---------------------------------------------------------------------------


async def test_web_print_concurrent_reorder_overlap(pg_env: dict[str, Any]) -> None:  # noqa: F811
    """Web ``problem_print`` blocks behind a concurrent reorder and renders only the new sample."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_ctx(session)
                req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/print")
                task = asyncio.create_task(web_problems_route.problem_print(req, "A", ctx))
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        body = (await _collect_response_body(resp)).decode("utf-8")
        assert resp.status_code == 200
        assert NEW_SAMPLE_IN.decode().strip() in body
        assert SECRET_IN.decode().strip() not in body
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


async def test_arena_pdf_print_concurrent_reorder_overlap(
    pg_env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Arena ``arena_problem_print`` blocks behind a concurrent reorder and passes only committed samples."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    captured_specs: list[RenderJobSpec] = []
    fake_pdf = tmp_path / "rendered.pdf"
    fake_pdf.write_bytes(_minimal_pdf_bytes())

    async def _fake_ensure_pdf(_runtime: Any, _spool: Any, spec: RenderJobSpec, **_kwargs: Any) -> Path:
        captured_specs.append(spec)
        return fake_pdf

    monkeypatch.setattr(arena_print_route, "ensure_problem_pdf", _fake_ensure_pdf)
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="arena", problem_id=ARENA_PROB, tc_root=pg_env["tc_root"]
            )
            async with factory() as session:
                reader_pid = await backend_pid(session)
                user = await _load_arena_user(session)
                req = _fake_request(arena_app, "/problems/393/print", valkey=_FakeValkey())
                task = asyncio.create_task(
                    arena_print_route.arena_problem_print(req, 393, current_user=user, session=session)
                )
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        assert resp.status_code == 200
        assert len(captured_specs) == 1
        manifest_text = str(captured_specs[0].manifest())
        assert NEW_SAMPLE_IN.decode().strip() in manifest_text
        assert SECRET_IN.decode().strip() not in manifest_text
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


async def test_web_booklet_concurrent_reorder_and_statement_format_swap_under_lock(
    pg_env: dict[str, Any],  # noqa: F811
) -> None:
    """Web booklet waits out a concurrent sample reorder + MD->PDF statement swap with no race or secret leak."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    stmt_root: Path = pg_env["stmt_root"]
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="contest", problem_id=WEB_PROB_A, tc_root=pg_env["tc_root"]
            )
            # Also swap WEB_PROB_A statement from Markdown to PDF while holding the problem lock.
            (stmt_root / f"{WEB_PROB_A}-statement.md").unlink()
            (stmt_root / f"{WEB_PROB_A}-statement.pdf").write_bytes(_minimal_pdf_bytes())

            async with factory() as session:
                reader_pid = await backend_pid(session)
                ctx = await _load_web_admin_ctx(session)
                req = _fake_request(web_app, f"/c/{CONTEST_SLUG}/admin/booklet", valkey=_FakeValkey())
                task = asyncio.create_task(web_booklet_route.request_problem_booklet(req, ctx))
                await _wait_for_blocked_reader(engine, reader_pid)
                await tx.commit()
                resp = await task

        assert resp.status_code == 200
        spool = RenderSpool(web_settings.SPOOL_DIR)  # type: ignore[arg-type]
        manifests: list[str] = []
        for entry in spool.jobs_dir.iterdir():
            if entry.is_dir():
                job = spool.load_job(entry.name)
                manifests.append(str(job.manifest()))
        combined = "\n".join(manifests)
        assert NEW_SAMPLE_IN.decode().strip() in combined
        assert SECRET_IN.decode().strip() not in combined
        # Problem A switched to PDF statement under lock, so its samples job records statement == "pdf".
        assert "'statement': 'pdf'" in combined
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


# ---------------------------------------------------------------------------
# Finding #1: Arena under-lock visibility revocation (enabled = False)
# ---------------------------------------------------------------------------


async def test_arena_under_lock_disable_revokes_access_across_all_public_routes(
    pg_env: dict[str, Any],  # noqa: F811
) -> None:
    """When an Arena problem is disabled while a non-owner waits on the lock, all 4 routes return 404."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    cache_dir = export_cache_dir(pg_env["cache_root"])
    old_timeout = locked_module.DOWNLOAD_LOCK_TIMEOUT_MS
    locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = 5000
    try:
        async with engine.connect() as writer:
            tx = await writer.begin()
            await _swap_sample_and_secret_under_lock(
                writer, domain="arena", problem_id=ARENA_PROB, tc_root=pg_env["tc_root"]
            )
            await writer.execute(
                update(db_schema.arena_problems)
                .where(db_schema.arena_problems.c.id == ARENA_PROB)
                .values(enabled=False)
            )

            async with (
                factory() as s_detail,
                factory() as s_exp,
                factory() as s_smp,
                factory() as s_pdf,
            ):
                pids = [await backend_pid(s) for s in (s_detail, s_exp, s_smp, s_pdf)]
                u_detail = await _load_arena_user(s_detail, ARENA_OTHER_ID)
                u_exp = await _load_arena_user(s_exp, ARENA_OTHER_ID)
                u_smp = await _load_arena_user(s_smp, ARENA_OTHER_ID)
                u_pdf = await _load_arena_user(s_pdf, ARENA_OTHER_ID)

                t_detail = asyncio.create_task(
                    arena_detail_route.arena_problem_detail(
                        _fake_request(arena_app, "/problems/393"),
                        393,
                        back_category_slugs=[],
                        continue_submission=None,
                        current_user=u_detail,
                        session=s_detail,
                    )
                )
                t_exp = asyncio.create_task(
                    arena_downloads_route.arena_problem_export(393, current_user=u_exp, session=s_exp)
                )
                t_smp = asyncio.create_task(
                    arena_downloads_route.arena_problem_sample_testcases_zip(393, current_user=u_smp, session=s_smp)
                )
                t_pdf = asyncio.create_task(
                    arena_print_route.arena_problem_print(
                        _fake_request(arena_app, "/problems/393/print", valkey=_FakeValkey()),
                        393,
                        current_user=u_pdf,
                        session=s_pdf,
                    )
                )
                for pid in pids:
                    await _wait_for_blocked_reader(engine, pid)
                await tx.commit()

                for task in (t_detail, t_exp, t_smp, t_pdf):
                    with pytest.raises(HTTPException) as exc_info:
                        await task
                    assert exc_info.value.status_code == 404

        assert not cache_dir.exists() or list(cache_dir.iterdir()) == []
    finally:
        locked_module.DOWNLOAD_LOCK_TIMEOUT_MS = old_timeout


# ---------------------------------------------------------------------------
# Finding #3: Standard sample missing .out returns 409 and caches nothing
# ---------------------------------------------------------------------------


async def test_standard_sample_missing_output_returns_409_and_caches_nothing(
    pg_env: dict[str, Any],  # noqa: F811
) -> None:
    """Missing ``001.out`` on a standard problem returns 409 on Web and Arena exports without caching."""
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    tc_root: Path = pg_env["tc_root"]
    cache_dir = export_cache_dir(pg_env["cache_root"])

    (tc_root / CONTEST_TC_SUBDIR / WEB_PROB_A / "001.out").unlink()
    (tc_root / ARENA_TC_SUBDIR / ARENA_PROB / "001.out").unlink()

    async with factory() as session:
        ctx = await _load_web_ctx(session)
        web_resp = await web_problems_route.problem_export(
            _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/export"), "A", ctx
        )
    assert web_resp.status_code == 409

    async with factory() as session:
        user = await _load_arena_user(session)
        with pytest.raises(HTTPException) as arena_exc:
            await arena_downloads_route.arena_problem_export(393, current_user=user, session=session)
    assert arena_exc.value.status_code == 409

    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# Finding #6: Interactive pages display samples_unavailable notice when fenced
# ---------------------------------------------------------------------------


async def test_interactive_pages_show_samples_unavailable_when_fenced(
    pg_env: dict[str, Any],  # noqa: F811
) -> None:
    """Interactive Web detail, Web print (503), and Arena detail render the unavailable notice when fenced."""
    engine: AsyncEngine = pg_env["engine"]
    factory: async_sessionmaker[AsyncSession] = pg_env["factory"]
    async with engine.begin() as conn:
        await conn.execute(
            update(db_schema.problems)
            .where(db_schema.problems.c.id == WEB_PROB_A)
            .values(validator_type=ProblemValidatorType.INTERACTIVE)
        )
        await conn.execute(
            update(db_schema.arena_problems)
            .where(db_schema.arena_problems.c.id == ARENA_PROB)
            .values(validator_type=ProblemValidatorType.INTERACTIVE)
        )

    web_journal = _write_unresolved_journal(web_settings.PROBLEM_TESTCASE_DIR, "contest", WEB_PROB_A)
    arena_journal = _write_unresolved_journal(arena_settings.PROBLEM_TESTCASE_DIR, "arena", ARENA_PROB)
    try:
        async with factory() as session:
            ctx = await _load_web_ctx(session)
            w_detail = await web_problems_route.problem_detail(
                _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A"), "A", ctx
            )
        assert "temporarily unavailable" in (await _collect_response_body(w_detail)).decode().lower()

        async with factory() as session:
            ctx = await _load_web_ctx(session)
            w_print = await web_problems_route.problem_print(
                _fake_request(web_app, f"/c/{CONTEST_SLUG}/problems/A/print"), "A", ctx
            )
        assert w_print.status_code == 503
        assert "Retry-After" in w_print.headers
        assert "temporarily unavailable" in (await _collect_response_body(w_print)).decode().lower()

        async with factory() as session:
            user = await _load_arena_user(session)
            a_detail = await arena_detail_route.arena_problem_detail(
                _fake_request(arena_app, "/problems/393"),
                393,
                back_category_slugs=[],
                continue_submission=None,
                current_user=user,
                session=session,
            )
        assert "temporarily unavailable" in (await _collect_response_body(a_detail)).decode().lower()
    finally:
        web_journal.unlink(missing_ok=True)
        arena_journal.unlink(missing_ok=True)
