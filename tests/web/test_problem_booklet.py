#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The contest problem booklet: front-matter content and admin routes (#269).

Contract: the cover carries the contest name, start date and time in the
contest timezone, URL, and the platform credit; the rules
page states the contest's schedule, ranking, penalty, and each allowed
language's neutral commands, in English; requesting the booklet enqueues each
uncached part once; the status reflects the spool and Valkey; the download
merges the cached parts in order and refuses while any part is missing.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
import valkey.asyncio as aivalkey
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader, PdfWriter
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_languages
from shared.language_configs import default_language_seed_rows
from shared.services.render_queue import RENDER_PENDING_KEY, RenderAttempt, finish_render, marker_key
from shared.services.render_spool import RenderSpool, RenderTemplate
from shared.services.valkey_service import ValkeyRuntime
from tests.web._contest_admin_test_support import actor_token, admin_on, build_contest_admin_app
from web.config import settings
from web.models.contest import Contest
from web.models.language import Language
from web.models.users import UberAdmin
from web.routes.contest_admin_booklet import router as booklet_router
from web.services.problem_booklet import BookletPart, booklet_parts
from web.services.problem_booklet.content import build_cover_spec, build_rules_spec
from web.version import APP_VERSION

pytestmark = pytest.mark.asyncio


def _language(**overrides: object) -> Language:
    values = next(row for row in default_language_seed_rows() if row["id"] == overrides.get("id", "gcc-c17"))
    values.update(overrides)
    return Language(**values)


def _pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _runtime(client: aivalkey.Valkey) -> ValkeyRuntime:
    runtime = ValkeyRuntime(valkey_url="redis://127.0.0.1:6379/15", healthcheck_interval_s=60)
    runtime._client = client  # type: ignore[assignment]
    runtime._is_available = True
    return runtime


async def _booklet_parts(session: AsyncSession, contest: Contest) -> list[BookletPart]:
    return await booklet_parts(
        session,
        contest,
        statement_dir=settings.PROBLEM_STATEMENT_DIR,
        testcase_dir=settings.PROBLEM_TESTCASE_DIR,
    )


async def _settle(client: aivalkey.Valkey, render_hash: str | None, *, error: str | None) -> None:
    """Settle the live attempt of ``render_hash`` the way the renderer worker does."""
    assert render_hash is not None
    token = await client.get(marker_key(render_hash))
    assert token is not None, "no attempt is waiting"
    attempt = RenderAttempt(render_hash, token)
    assert await finish_render(_runtime(client), attempt, error=error, error_ttl_seconds=60)


# ── Content ──────────────────────────────────────────────────────────────────


async def test_cover_carries_name_date_and_url(running_contest: Contest) -> None:
    spec = build_cover_spec(running_contest)

    assert spec.template is RenderTemplate.COVER
    assert spec.fields["title"] == "Test Contest"
    assert spec.fields["footer"] == "http://test.example.com"
    assert settings.BRAND_NAME in spec.fields["colophon"]
    assert APP_VERSION in spec.fields["colophon"]


async def test_cover_prints_the_start_in_the_contest_timezone(running_contest: Contest) -> None:
    running_contest.start_time = datetime(2026, 10, 17, 16, 0, tzinfo=UTC)
    running_contest.contest_timezone = "America/Sao_Paulo"

    assert build_cover_spec(running_contest).fields["subtitle"] == "October 17, 2026 — 13:00 (America/Sao_Paulo)"


async def test_cover_omits_an_empty_url(running_contest: Contest) -> None:
    running_contest.contest_url = "  "
    assert "footer" not in build_cover_spec(running_contest).fields


async def test_rules_page_states_the_contest_rules(running_contest: Contest) -> None:
    running_contest.wa_penalty = 20
    running_contest.ce_adds_penalty = True
    running_contest.accept_pe = False

    markdown = build_rules_spec(running_contest, [_language()]).markdown

    assert markdown.startswith("# Contest rules")
    assert "| Scoreboard freezes | " in markdown
    assert "| Answers stop | " in markdown
    assert "1. Most problems solved" in markdown
    assert "20 min per failed attempt" in markdown
    assert "WA, RE, TLE, MLE, OLE, CE, PE" in markdown
    assert "PE) counts as accepted" not in markdown


async def test_rules_page_lists_neutral_language_commands(running_contest: Contest) -> None:
    markdown = build_rules_spec(running_contest, [_language()]).markdown

    assert "### C (GCC, C17)" in markdown
    assert "Source file: `source.c`" in markdown
    assert "\n$ gcc -std=gnu17 -O2 -D_GNU_SOURCE -o solution source.c -lm\n" in markdown
    assert "\n$ ./solution\n" in markdown
    assert "/sandbox" not in markdown


async def test_rules_page_lists_gnu_cpp_command(running_contest: Contest) -> None:
    """Print the actual GNU C++ seed command in the booklet."""
    markdown = build_rules_spec(running_contest, [_language(id="gcc-cpp23")]).markdown

    assert "### C++ (G++, C++23)" in markdown
    assert "\n$ g++ -std=gnu++23 -O2 -o solution source.cpp\n" in markdown
    assert "\n$ ./solution\n" in markdown
    assert "/sandbox" not in markdown


async def test_rules_page_draws_the_phase_timeline(running_contest: Contest) -> None:
    # A fixed morning start keeps the window inside one day whenever the test runs.
    running_contest.start_time = datetime(2026, 8, 21, 10, 0, tzinfo=UTC)
    running_contest.contest_timezone = "UTC"
    running_contest.duration_minutes = 200
    running_contest.stop_updating_scoreboard = 150
    running_contest.stop_answers_after = 180

    markdown = build_rules_spec(running_contest, [_language()]).markdown

    assert '<rect class="noca-print-phase-live" x="0.0" y="0" width="750.0"' in markdown
    assert '<rect class="noca-print-phase-frozen" x="750.0" y="0" width="150.0"' in markdown
    assert '<rect class="noca-print-phase-silence" x="900.0" y="0" width="100.0"' in markdown
    assert "Live scoreboard <strong>10:00–12:30</strong>" in markdown
    assert 'style="' not in markdown


async def test_timeline_legend_shows_dates_when_the_contest_spans_days(running_contest: Contest) -> None:
    running_contest.duration_minutes = 3 * 24 * 60
    running_contest.stop_updating_scoreboard = 3 * 24 * 60 - 20
    running_contest.stop_answers_after = 3 * 24 * 60 - 10

    markdown = build_rules_spec(running_contest, [_language()]).markdown

    start = running_contest.local_start_time
    assert f"Live scoreboard <strong>{start:%Y-%m-%d %H:%M}–" in markdown


async def test_timeline_omits_an_empty_phase(running_contest: Contest) -> None:
    running_contest.duration_minutes = 120
    running_contest.stop_updating_scoreboard = 120
    running_contest.stop_answers_after = 120

    markdown = build_rules_spec(running_contest, [_language()]).markdown

    assert '<rect class="noca-print-phase-live" x="0.0" y="0" width="1000.0"' in markdown
    assert '<rect class="noca-print-phase-frozen"' not in markdown
    assert '<rect class="noca-print-phase-silence"' not in markdown


async def test_rules_page_escapes_administrator_text(running_contest: Contest) -> None:
    markdown = build_rules_spec(running_contest, [_language(name="C$ <b>", version="v*1*")]).markdown

    assert "### C\\$ \\<b\\>" in markdown
    assert "v\\*1\\*" in markdown


# ── Routes ───────────────────────────────────────────────────────────────────


@pytest.fixture
def spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RenderSpool:
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    return RenderSpool(tmp_path)


async def _client(
    session: AsyncSession, contest: Contest, uberadmin: UberAdmin, valkey_client: aivalkey.Valkey
) -> AsyncClient:
    session.add(_language())
    await session.flush()
    await session.execute(insert(contest_languages).values(contest_id=contest.id, language_id="gcc-c17"))
    admin = await admin_on(session, contest, uberadmin, "booklet_admin")
    app, auth_service = build_contest_admin_app(session, routers=(booklet_router,))
    app.state.valkey_runtime = _runtime(valkey_client)
    await session.commit()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    client.cookies.set("noca_access_token", actor_token(auth_service, username=admin.username, contest_id=contest.id))
    return client


async def test_request_enqueues_each_part_once(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    valkey_client: aivalkey.Valkey,
    spool: RenderSpool,
) -> None:
    async with await _client(session, running_contest, uberadmin, valkey_client) as client:
        first = await client.post(f"/c/{running_contest.login_slug}/admin/booklet")
        second = await client.post(f"/c/{running_contest.login_slug}/admin/booklet")

    assert first.status_code == 200
    assert "Rendering 0 of 2 parts" in first.text
    assert 'hx-trigger="every 2s"' in first.text
    assert second.status_code == 200
    assert await valkey_client.llen(RENDER_PENDING_KEY) == 2
    assert len(list(spool.jobs_dir.iterdir())) == 2


async def test_status_and_download_after_render(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    valkey_client: aivalkey.Valkey,
    spool: RenderSpool,
) -> None:
    async with await _client(session, running_contest, uberadmin, valkey_client) as client:
        slug = running_contest.login_slug
        await client.post(f"/c/{slug}/admin/booklet")

        early = await client.get(f"/c/{slug}/admin/booklet.pdf", follow_redirects=False)
        assert early.status_code == 303

        # Column defaults exist only in the database until the object is refreshed.
        await session.refresh(running_contest)
        parts = await _booklet_parts(session, running_contest)
        for pages, part in zip((1, 2), parts, strict=True):
            spool.publish_pdf(part.render_hash, _pdf(pages))
            await _settle(valkey_client, part.render_hash, error=None)

        status = await client.get(f"/c/{slug}/admin/booklet/status")
        assert "Download booklet" in status.text
        assert "hx-trigger" not in status.text

        download = await client.get(f"/c/{slug}/admin/booklet.pdf")

    assert download.status_code == 200
    assert download.headers["content-type"] == "application/pdf"
    assert 'filename="test-contest-problem-booklet.pdf"' in download.headers["content-disposition"]
    assert len(PdfReader(io.BytesIO(download.content)).pages) == 3


async def test_failed_part_offers_a_retry(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    valkey_client: aivalkey.Valkey,
    spool: RenderSpool,
) -> None:
    async with await _client(session, running_contest, uberadmin, valkey_client) as client:
        slug = running_contest.login_slug
        await client.post(f"/c/{slug}/admin/booklet")
        await session.refresh(running_contest)
        cover = (await _booklet_parts(session, running_contest))[0]
        await _settle(valkey_client, cover.render_hash, error="Chromium crashed")

        status = await client.get(f"/c/{slug}/admin/booklet/status")

    assert "Chromium crashed" in status.text
    assert "Retry" in status.text


async def test_booklet_is_disabled_without_a_spool(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    valkey_client: aivalkey.Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SPOOL_DIR", None)
    async with await _client(session, running_contest, uberadmin, valkey_client) as client:
        status = await client.get(f"/c/{running_contest.login_slug}/admin/booklet/status")
        posted = await client.post(f"/c/{running_contest.login_slug}/admin/booklet")

    assert "not configured" in status.text
    assert "not configured" in posted.text
    assert await valkey_client.llen(RENDER_PENDING_KEY) == 0


async def test_export_page_loads_htmx_for_the_booklet_card(
    session: AsyncSession,
    running_contest: Contest,
    uberadmin: UberAdmin,
    valkey_client: aivalkey.Valkey,
    spool: RenderSpool,
) -> None:
    """The card fetches its status with ``hx-trigger="load"``, which needs HTMX on the page."""
    from web.routes.contest_admin_export import router as export_router

    session.add(_language())
    await session.flush()
    admin = await admin_on(session, running_contest, uberadmin, "booklet_page_admin")
    app, auth_service = build_contest_admin_app(
        session,
        routers=(export_router, booklet_router),
        extra_scoped_stub_names=("view", "contest_reports_pdf", "contest_events_report_pdf"),
    )
    app.state.valkey_runtime = _runtime(valkey_client)
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        client.cookies.set(
            "noca_access_token", actor_token(auth_service, username=admin.username, contest_id=running_contest.id)
        )
        response = await client.get(f"/c/{running_contest.login_slug}/admin/export")

    assert response.status_code == 200
    assert "htmx.min.js" in response.text
    assert 'hx-trigger="load"' in response.text
    assert f"/c/{running_contest.login_slug}/admin/booklet/status" in response.text
