#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Access control, retry responses, and the centralized export interface."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

from shared.enumerations import RoleEnum
from shared.services.render_pdf import RenderPdfError
from shared.services.render_spool import RenderJobSpec, RenderTemplate
from web import dependencies
from web.config import settings
from web.routes import contest_admin_export as routes
from web.services.export_rate_limit import web_admin_export_rate_limit


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["clarifications", "submissions", "users-per-site"])
@pytest.mark.parametrize("role", list(RoleEnum))
@pytest.mark.parametrize("base_url", ["", "https://exports.test/prefix/"])
async def test_pdf_authorizes_admins_before_snapshot_and_releases_database(
    kind: str, role: RoleEnum, base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contest = SimpleNamespace(login_slug="example", upcoming=kind == "users-per-site")
    session = AsyncMock()
    app = FastAPI()
    app.include_router(routes.router)
    app.add_api_route("/c/{slug}/login", lambda: None, name="contest_login_get")
    app.dependency_overrides[dependencies.get_contest_by_slug] = lambda: contest
    app.dependency_overrides[dependencies.get_db] = lambda: session
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(dependencies, "get_actor_from_token", AsyncMock(return_value=SimpleNamespace(role=role)))
    monkeypatch.setattr(settings, "SPOOL_DIR", tmp_path)
    monkeypatch.setattr(settings, "WEB_URL_BASE", base_url)
    spec = RenderJobSpec(RenderTemplate.CONTEST_RECORDS, data={"kind": kind, "rows": []})
    snapshot = AsyncMock(return_value=spec)
    monkeypatch.setattr(routes, "build_contest_records_spec", snapshot)
    monkeypatch.setattr(routes, "build_users_per_site_report", snapshot)
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-report")

    async def wait(*args: object, **kwargs: object) -> Path:
        session.rollback.assert_awaited_once()
        assert args[2] == spec
        return path

    waiter = AsyncMock(side_effect=wait)
    monkeypatch.setattr(routes, "ensure_render_pdf", waiter)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/c/example/admin/users-per-site-report"
            if kind == "users-per-site"
            else f"/c/example/admin/export/{kind}.pdf"
        )
    if role in (RoleEnum.ADMIN, RoleEnum.UBERADMIN):
        assert response.status_code == 200
        if kind == "users-per-site":
            assert snapshot.await_args.args[2] == (base_url.rstrip("/") or "http://test") + "/c/example/login"
        else:
            assert snapshot.await_args.kwargs["base_url"] == (base_url or "http://test")
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["content-type"] == "application/pdf"
        filename = "noca-users-per-site-example.pdf" if kind == "users-per-site" else f"example-{kind}.pdf"
        assert filename in response.headers["content-disposition"]
        assert response.content == path.read_bytes()
    else:
        assert response.status_code == 403
        snapshot.assert_not_awaited()
        waiter.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,scenario,status",
    [
        (kind, scenario, status)
        for kind in ("clarifications", "submissions", "users-per-site")
        for scenario, status in (("upcoming", 403), ("disabled", 503), ("timeout", 503), ("spool", 503))
        if kind != "users-per-site" or scenario != "upcoming"
    ],
)
async def test_pdf_handles_start_gate_and_retryable_render_failures(
    kind: str, scenario: str, status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    app.include_router(routes.router)
    app.add_api_route("/c/{slug}/login", lambda: None, name="contest_login_get")
    ctx = SimpleNamespace(
        contest=SimpleNamespace(login_slug="example", upcoming=scenario == "upcoming"), session=AsyncMock()
    )
    app.dependency_overrides[dependencies.get_contest_admin_context] = lambda: ctx
    app.dependency_overrides[web_admin_export_rate_limit] = lambda: None
    app.state.valkey_runtime = object()
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "disabled" else tmp_path)
    snapshot = AsyncMock(return_value=RenderJobSpec(RenderTemplate.CONTEST_RECORDS))
    monkeypatch.setattr(routes, "build_contest_records_spec", snapshot)
    monkeypatch.setattr(routes, "build_users_per_site_report", snapshot)
    waiter = AsyncMock(
        side_effect=OSError("private path") if scenario == "spool" else RenderPdfError("Still rendering")
    )
    monkeypatch.setattr(routes, "ensure_render_pdf", waiter)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/c/example/admin/users-per-site-report"
            if kind == "users-per-site"
            else f"/c/example/admin/export/{kind}.pdf"
        )
    assert response.status_code == status
    if scenario in ("timeout", "spool"):
        assert response.headers["retry-after"] == "5"
        assert "private path" not in response.text
    else:
        snapshot.assert_not_awaited()
        waiter.assert_not_awaited()


@pytest.mark.parametrize("scenario", ["ready", "upcoming", "disabled"])
def test_export_page_groups_six_reports_and_handles_unavailable_states(scenario: str) -> None:
    root = Path(__file__).resolve().parents[2]
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"_base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader([root / "web/template", root / "shared/template"]),
            ]
        ),
        autoescape=select_autoescape(),
    )

    def url_for(name: str, **kwargs: str) -> str:
        paths = {
            "users_per_site_report": "/c/example/admin/users-per-site-report",
            "contest_reports_pdf": "/c/example/stats/pdf",
            "export_clarifications_pdf": "/c/example/admin/export/clarifications.pdf",
            "export_submissions_pdf": "/c/example/admin/export/submissions.pdf",
            "export_submissions_history_pdf": "/c/example/admin/export/submissions-history.pdf",
            "contest_events_report_pdf": "/c/example/stats/events/pdf",
        }
        return paths.get(name, f"/stub/{name}")

    html = env.get_template("admin/export.html").render(
        contest=SimpleNamespace(
            contest_name="Example <contest>", login_slug="example", upcoming=scenario == "upcoming"
        ),
        pdf_configured=scenario != "disabled",
        request=SimpleNamespace(url_for=url_for),
        current_user=SimpleNamespace(role=RoleEnum.ADMIN),
        RoleEnum=RoleEnum,
    )
    assert "Example &lt;contest&gt;" in html
    assert "Contest reports" in html
    assert "Users per site" in html
    assert "Statistics" in html and "Clarifications" in html and "Submissions" in html
    if scenario == "ready":
        assert '/c/example/stats/pdf"' in html
        assert '/c/example/admin/export/clarifications.pdf"' in html
        assert '/c/example/admin/export/submissions.pdf"' in html
        assert html.count('target="_blank"') == 6
        assert '/c/example/stats/events/pdf"' in html
        assert '/c/example/admin/users-per-site-report"' in html
    else:
        assert html.count(" disabled") == (5 if scenario == "upcoming" else 6)
        assert ('/c/example/admin/users-per-site-report"' in html) == (scenario == "upcoming")
        assert '/c/example/admin/export/clarifications.pdf"' not in html
