#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Authorization, report snapshots, and real renderer pagination for contest PDFs."""

from __future__ import annotations

import io
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader

from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.enumerations import RoleEnum
from shared.services.render_pdf import RenderPdfError
from shared.services.render_spool import RenderSpool
from tests.web.test_contest_report_service import _make_submission
from web.config import settings
from web.dependencies import get_contest_context
from web.routes import contest_reports as routes
from web.services.contest_report_cache import _chart_data
from web.services.contest_report_pdf_service import build_contest_report_spec
from web.services.contest_report_query_service import ContestReportProblemRow
from web.services.contest_report_service import compute_contest_report
from web.services.contest_report_service.models import LanguageInfo
from web.services.export_rate_limit import web_admin_export_rate_limit, web_contest_report_rate_limit


def _context(active_teams: int = 31, *, problem_count: int = 1) -> tuple[SimpleNamespace, dict]:
    """Build actual report aggregates including the Performance chart and last team."""
    contest = SimpleNamespace(
        contest_name="Contest <example>",
        login_slug="example",
        upcoming=False,
        duration_minutes=300,
        accept_pe=False,
        wa_penalty=20,
        ce_adds_penalty=False,
    )
    submissions = [
        replace(
            _make_submission(f"s{i}", seconds=300 + i),
            team_id=f"t{i}",
            team_fullname=f"Team {i:03d}",
            team_username=f"team{i:03d}",
        )
        for i in range(active_teams)
    ]
    report = compute_contest_report(
        contest,
        submissions,
        [
            ContestReportProblemRow(id=f"prob-{i}", ordinal=i, title=f"P{i}", color="#ff0000")
            for i in range(1, problem_count + 1)
        ],
        [LanguageInfo(id="lang-1", name="Python", icon="")],
        active_teams,
    )
    context = {
        "report": asdict(report),
        "chart_data": {**_chart_data(report), "duration_minutes": 300, "elapsed_minutes": None},
        "selected_site_name": "Site <one>",
    }
    return contest, context


@pytest.mark.parametrize("site_name", [None, "Site <one>"])
def test_snapshot_is_scoped_escaped_and_content_addressed(site_name: str | None) -> None:
    contest, context = _context()
    context["selected_site_name"] = site_name
    spec = build_contest_report_spec(contest, context, brand_name="NOCA Contest")
    html = build_page(spec)
    assert 'data-bs-theme="light"' in html
    assert "Contest &lt;example&gt;" in html
    assert f"Site: <strong>{'Site &lt;one&gt;' if site_name else 'All sites'}</strong>" in " ".join(html.split())
    # Existing cached reports must not hide the newly explicit site identity.
    old_spec = replace(spec, data={key: value for key, value in spec.data.items() if key != "site_label"})
    assert old_spec.render_hash != spec.render_hash
    old_layout = replace(spec, fields={"title": spec.fields["title"]})
    assert old_layout.render_hash != spec.render_hash
    assert "data:image/svg+xml;base64," in html
    assert 'src="/assets/balloon' not in html
    assert spec.number_pages
    other = build_contest_report_spec(
        contest, {**context, "selected_site_name": "Other site"}, brand_name="NOCA Contest"
    )
    assert spec.render_hash != other.render_hash
    context["chart_data"]["elapsed_minutes"] = 123
    assert spec.render_hash != build_contest_report_spec(contest, context, brand_name="Other brand").render_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [RoleEnum.ADMIN, RoleEnum.JUDGE, RoleEnum.UBERADMIN])
async def test_pdf_preserves_site_and_releases_database_before_waiting(
    role: RoleEnum,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contest, context = _context()
    session = AsyncMock()
    ctx = SimpleNamespace(contest=contest, actor=SimpleNamespace(role=role), session=session)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_contest_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.dependency_overrides[web_contest_report_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    load = AsyncMock(return_value=context)
    monkeypatch.setattr(routes, "_report_context", load)
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-report")

    async def wait(*args: object, **kwargs: object) -> Path:
        session.rollback.assert_awaited_once()
        assert args[2].data["selected_site_name"] == "Site <one>"
        return path

    monkeypatch.setattr(routes, "ensure_render_pdf", wait)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/stats/pdf?site=site-1")
    assert response.status_code == 200
    assert response.content == path.read_bytes()
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert "inline" in response.headers["content-disposition"]
    assert load.await_args.args[2] == "site-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,status",
    [
        ("team", 403),
        ("staff", 403),
        ("upcoming", 403),
        ("disabled", 503),
        ("empty", 409),
        ("timeout", 503),
        ("spool", 503),
    ],
)
async def test_pdf_refuses_invalid_access_and_reports_unavailability(
    scenario: str,
    status: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contest, context = _context()
    contest.upcoming = scenario == "upcoming"
    role = {"team": RoleEnum.TEAM, "staff": RoleEnum.STAFF}.get(scenario, RoleEnum.ADMIN)
    if scenario == "empty":
        context["report"]["total_submissions"] = 0
    ctx = SimpleNamespace(contest=contest, actor=SimpleNamespace(role=role), session=AsyncMock())
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_contest_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.dependency_overrides[web_contest_report_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "disabled" else tmp_path)
    monkeypatch.setattr(routes, "_report_context", AsyncMock(return_value=context))
    wait = AsyncMock(
        side_effect=OSError("private path") if scenario == "spool" else RenderPdfError("Still being generated")
    )
    monkeypatch.setattr(routes, "ensure_render_pdf", wait)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/c/example/stats/pdf")
    assert response.status_code == status
    if scenario in {"timeout", "spool"}:
        assert response.headers["retry-after"] == "5"
        assert "private path" not in response.text
    else:
        wait.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("site_name", [None, "Site <one>"])
async def test_real_pdf_has_landscape_sections_complete_charts_and_all_teams(
    tmp_path: Path, site_name: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    contest, context = _context(active_teams=80)
    context["selected_site_name"] = site_name
    spec = build_contest_report_spec(contest, context, brand_name="NOCA Contest")
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    try:
        pdf = await printer.print_page(build_page(spec))
    finally:
        await printer.stop()
    caplog.clear()
    pdf = _with_footer(pdf, spec)
    assert not any("Object count" in record.message for record in caplog.records)
    reader = PdfReader(io.BytesIO(pdf), strict=True)
    texts = [page.extract_text() for page in reader.pages]
    assert all(spec.footer_credit in text for text in texts)
    assert f"Site: {site_name or 'All sites'}" in " ".join(texts[0].split())
    headings = [
        "Highlights",
        "Performance",
        "Submissions Distribution by Problem",
        "AC Solves Distribution by Problem",
        "Problem Race",
        "Submissions by Time",
        "Submissions by Problem and Verdict",
        "Submissions by Problem and Language",
        "Submissions by Language and Verdict",
        "Submissions by Team and Problem",
    ]
    locations = [next(i for i, text in enumerate(texts) if title in text) for title in headings]
    assert locations == sorted(set(locations)), "each section must begin on a new page"
    for page in reader.pages:
        assert (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == (842, 595)
    assert "Team 079" in "\n".join(texts), "the scrollable team table lost its final row"
    for i in locations[1:6]:
        assert list(reader.pages[i].images), "a chart was missing or moved away from its section"
    spool = RenderSpool(tmp_path)
    render_hash = spool.materialize(spec)
    assert spool.load_job(render_hash).render_hash == spec.render_hash


@pytest.mark.asyncio
async def test_submissions_distribution_headers_stay_vertical_in_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PDF rotates the same headers as the Stats page, Submissions included."""
    from playwright.async_api import Page

    contest, context = _context(active_teams=1, problem_count=3)
    spec = build_contest_report_spec(contest, context, brand_name="NOCA Contest")
    original_pdf = Page.pdf
    modes: list[list[str]] = []

    async def capture_and_print(page: Page, **kwargs: object) -> bytes:
        await page.emulate_media(media="print")
        modes.extend(
            await page.locator("section:has(#report1-caption) thead th").evaluate_all(
                "ths => ths.map(th => [th.textContent.trim(), getComputedStyle(th).writingMode])"
            )
        )
        return await original_pdf(page, **kwargs)

    monkeypatch.setattr(Page, "pdf", capture_and_print)
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
    except Exception as exc:
        await printer.stop()
        pytest.skip(f"Chromium cannot launch here: {exc}")
    try:
        await printer.print_page(build_page(spec))
    finally:
        await printer.stop()
    vertical = [label for label, mode in modes if mode == "vertical-rl"]
    assert vertical == [
        "Submissions",
        "Avg Submissions",
        "Median Submissions",
        "Dirt Ratio",
        "Avg Time Solved",
        "Median Time Solved",
        "Time First Solved",
    ]


@pytest.mark.asyncio
async def test_solves_distribution_stays_within_pdf_width_with_many_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forty problems add rows, retaining the same three printable columns."""
    from playwright.async_api import Page

    contest, context = _context(active_teams=1, problem_count=40)
    spec = build_contest_report_spec(contest, context, brand_name="NOCA Contest")
    original_pdf = Page.pdf

    async def check_table_and_print(page: Page, **kwargs: object) -> bytes:
        await page.emulate_media(media="print")
        for layout in await page.locator(".noca-report-distribution-layout").all():
            table_box = await layout.locator(".noca-report-table").bounding_box()
            chart_box = await layout.locator(".noca-report-stacked-chart").bounding_box()
            assert table_box is not None and chart_box is not None
            assert table_box["y"] == pytest.approx(chart_box["y"], abs=1)
            assert chart_box["x"] >= table_box["x"] + table_box["width"]
        section = page.locator("section:has(#report2-caption)")
        table = section.locator("table")
        assert await table.locator("thead th").all_text_contents() == ["Problem", "Teams Solved", "% Total"]
        assert await table.locator("tbody tr").count() == 40
        assert await table.locator("tbody tr:last-child th img").get_attribute("alt") == "Problem AN: P40"
        assert await table.evaluate("table => table.getBoundingClientRect().width") <= await section.evaluate(
            "section => section.getBoundingClientRect().width"
        )
        return await original_pdf(page, **kwargs)

    monkeypatch.setattr(Page, "pdf", check_table_and_print)
    printer = PdfPrinter(sandbox=False, timeout_seconds=30, max_pages=30)
    try:
        await printer.start()
        pdf = await printer.print_page(build_page(spec))
    finally:
        await printer.stop()
    (tmp_path / "stats-many-problems.pdf").write_bytes(pdf)
    texts = [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]
    start = next(i for i, text in enumerate(texts) if "AC Solves Distribution by Problem" in text)
    end = next(i for i, text in enumerate(texts) if "Problem Race" in text)
    assert "Teams Solved" in texts[start]
    assert "100.00%" in "\n".join(texts[start:end])


@pytest.mark.parametrize("scenario", ["ready", "upcoming", "empty"])
def test_pdf_button_keeps_site_scope_and_only_appears_for_available_reports(scenario: str) -> None:
    """Render the real report template and exercise its PDF link and data escaping."""
    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape
    from starlette.datastructures import URL

    root = Path(__file__).resolve().parents[2]
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"_base.html": "{% block extra_head %}{% endblock %}{% block content %}{% endblock %}"}),
                FileSystemLoader([root / "web/template", root / "shared/template"]),
            ]
        ),
        autoescape=select_autoescape(),
    )
    contest, context = _context()
    if scenario == "empty":
        context["report"]["total_submissions"] = 0
    context["chart_data"]["accept_label"] = "</script><script>alert(1)</script>"

    def url_for(name: str, **kwargs: str) -> URL:
        if name == "contest_reports_pdf":
            return URL(f"http://test/c/{kwargs['slug']}/stats/pdf")
        return URL(f"http://test/{name}")

    html = env.get_template("admin/stats.html").render(
        **context,
        contest=contest,
        access_blocked=scenario == "upcoming",
        selected_site_id="site-1",
        sites=[],
        current_user=SimpleNamespace(role=RoleEnum.ADMIN),
        RoleEnum=RoleEnum,
        request=SimpleNamespace(url_for=url_for),
    )
    if scenario == "ready":
        assert 'href="http://test/c/example/stats/pdf?site=site-1"' in html
        assert "Generate PDF" in html
        assert "</script><script>alert(1)</script>" not in html
        assert r"\u003c/script\u003e" in html
    else:
        assert "Generate PDF" not in html
