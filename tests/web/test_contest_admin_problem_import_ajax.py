#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""AJAX and no-JS contracts of the Contest problem ZIP import route.

The import form posts either as a plain browser form (303 redirects plus flash
messages) or through ``XMLHttpRequest`` (a JSON envelope the page's script
turns into navigation and inline errors). These tests pin both shapes for
success, validation failures, the two ways the file can be missing, and the
contest-editability gate.
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi_flash import setup_flash
from httpx import ASGITransport, AsyncClient
from jinja2 import ChoiceLoader, FileSystemLoader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from shared.enumerations import ProblemValidatorType
from shared.services.imageprocessing_service import ImageProcessingService
from tests.shared._checker_package import checker_package_bytes
from tests.web._web_templates import web_templates
from tests.web.test_problem_import_service import _make_language
from web.dependencies import ContestAdminContext, get_contest_admin_context
from web.error_handlers import register_error_handlers
from web.models.contest import Contest
from web.models.problem import Problem, ProblemCustomValidator
from web.models.users import UberAdmin
from web.routes.contest_admin_problem import router as problem_router
from web.routes.contest_admin_problem_edit import router as problem_edit_router
from web.routes.contest_admin_problem_io import router as problem_io_router
from web.routes.session import router as session_router
from web.template_globals import register_template_globals

REPO_ROOT = Path(__file__).resolve().parents[2]

_AJAX_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def _valid_package() -> bytes:
    """Build a minimal importable package."""
    meta = {
        "title": "AJAX Web Import",
        "time_limit_ms": 1000,
        "memory_limit_kb": 262144,
        "pids_limit": 64,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("problem.json", json.dumps(meta))
        archive.writestr("statement.md", "# Imported\n\nNo external links here.\n")
        archive.writestr("in/001.in", "1 2\n")
        archive.writestr("out/001.out", "3\n")
    return buffer.getvalue()


def _empty_filename_multipart() -> tuple[bytes, dict[str, str]]:
    """Build a multipart body whose ``zip_file`` file part has an empty filename.

    httpx encodes ``("", b"")`` as a plain form field, so the raw body is the
    only way to reach the route's missing-file guard with a file part.
    """
    boundary = "noca-test-boundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="zip_file"; filename=""\r\n'
        "Content-Type: application/zip\r\n"
        "\r\n"
        "\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _make_contest(uberadmin: UberAdmin, *, editable: bool) -> Contest:
    start = datetime.now(UTC) + timedelta(hours=2) if editable else datetime.now(UTC) - timedelta(minutes=30)
    return Contest(
        contest_name="Import AJAX Contest",
        contest_url="http://import-ajax.example.com",
        login_slug="import-ajax-editable" if editable else "import-ajax-running",
        start_time=start,
        duration_minutes=120,
        stop_answers_after=120,
        stop_updating_scoreboard=120,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )


def _build_app(session: AsyncSession, contest: Contest, actor: UberAdmin) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")

    templates = web_templates()
    templates.env.loader = ChoiceLoader(
        [
            FileSystemLoader(REPO_ROOT / "web" / "template"),
            FileSystemLoader(REPO_ROOT / "shared" / "template"),
        ]
    )
    templates.env.globals["app_version"] = "test"
    templates.env.globals["brand_name"] = "NOCA Contest"
    register_template_globals(templates)
    # `_base.html` resolves the keepalive route on every authenticated page.
    app.include_router(session_router)
    templates.env.globals["contest_minutes"] = lambda seconds: None if seconds is None else seconds // 60
    setup_flash(templates)
    app.state.templates = templates
    app.state.db_session = async_sessionmaker(session.bind, expire_on_commit=False)
    app.state.image_service = ImageProcessingService(logger=logging.getLogger(__name__))
    app.state.valkey_runtime = None

    shared_dir = REPO_ROOT / "shared"
    web_dir = REPO_ROOT / "web"
    app.mount("/static/vendor", StaticFiles(directory=shared_dir / "static" / "vendor"), name="static_vendor")
    app.mount("/static/shared/js", StaticFiles(directory=shared_dir / "static" / "js"), name="static_shared_js")
    app.mount("/static/css", StaticFiles(directory=web_dir / "static" / "css"), name="static_css")
    app.mount("/static/js", StaticFiles(directory=web_dir / "static" / "js"), name="static_js")
    app.mount("/static/img", StaticFiles(directory=web_dir / "static" / "img"), name="static_img")

    @app.get("/login", name="login_get")
    @app.get("/logout", name="logout")
    @app.get("/profile", name="profile_get")
    @app.get("/uberadmin", name="uberadmin_dashboard")
    async def _stub() -> dict[str, str]:
        return {"ok": "ok"}

    @app.get("/c/{slug}", name="contest_dashboard")
    @app.get("/c/{slug}/clock", name="contest_clock")
    @app.get("/c/{slug}/admin", name="view")
    async def _contest_stub(slug: str) -> dict[str, str]:
        return {"slug": slug}

    @app.get("/assets/balloon/{color}", name="balloon")
    async def _balloon(color: str) -> dict[str, str]:
        return {"color": color}

    app.include_router(problem_io_router)
    app.include_router(problem_edit_router)
    app.include_router(problem_router)
    register_error_handlers(app)

    async def _override_ctx() -> ContestAdminContext:
        return ContestAdminContext(contest=contest, session=session, actor=actor)

    app.dependency_overrides[get_contest_admin_context] = _override_ctx
    return app


async def _client(session: AsyncSession, uberadmin: UberAdmin, *, editable: bool = True) -> AsyncClient:
    contest = _make_contest(uberadmin, editable=editable)
    session.add(contest)
    await session.flush()
    app = _build_app(session, contest, uberadmin)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=False)


def _import_url(client: AsyncClient, slug: str) -> str:
    return f"/c/{slug}/admin/problems/import"


@pytest.mark.asyncio
async def test_import_success_ajax_returns_redirect_envelope(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """An AJAX import answers JSON pointing at the edit page."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", _valid_package(), "application/zip")},
            headers=_AJAX_HEADERS,
        )

    assert response.status_code == 200
    problem = (await session.execute(select(Problem).where(Problem.title == "AJAX Web Import"))).scalar_one()
    assert response.json() == {
        "ok": True,
        "redirect_to": f"http://testserver/c/{slug}/admin/problems/{problem.id}/edit",
    }


@pytest.mark.asyncio
async def test_import_success_without_ajax_still_redirects(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """Regression: a plain browser post keeps the 303-to-edit-page flow."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", _valid_package(), "application/zip")},
        )

    assert response.status_code == 303
    problem = (await session.execute(select(Problem).where(Problem.title == "AJAX Web Import"))).scalar_one()
    assert response.headers["location"] == f"http://testserver/c/{slug}/admin/problems/{problem.id}/edit"


@pytest.mark.asyncio
async def test_invalid_zip_ajax_returns_422_envelope(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """An unreadable archive answers the AJAX error envelope with no flash."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", b"this is not a zip", "application/zip")},
            headers=_AJAX_HEADERS,
        )
        import_form = await client.get(_import_url(client, slug))

    assert response.status_code == 422
    assert response.json() == {"ok": False, "errors": ["Invalid ZIP file."]}
    assert "Invalid ZIP file." not in import_form.text


@pytest.mark.asyncio
async def test_invalid_zip_without_ajax_redirects_with_flash(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """A plain browser post of a bad archive flashes the error on the form."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", b"this is not a zip", "application/zip")},
        )
        assert response.status_code == 303
        assert response.headers["location"] == f"http://testserver/c/{slug}/admin/problems/import"
        import_form = await client.get(response.headers["location"])

    assert "Invalid ZIP file." in import_form.text


@pytest.mark.asyncio
async def test_missing_file_part_ajax_returns_422_envelope(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """No ``zip_file`` part at all is a validation failure answered as JSON."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(_import_url(client, slug), headers=_AJAX_HEADERS)

    assert response.status_code == 422
    body = response.json()
    assert body["ok"] is False
    assert len(body["errors"]) == 1
    # The shared validation handler stays generic: no field names leak.
    assert "zip_file" not in body["errors"][0]


@pytest.mark.asyncio
async def test_missing_file_part_without_ajax_keeps_the_neutral_page(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """Without AJAX the validation handler still renders the neutral 422 page."""
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(_import_url(client, slug), headers={"Accept": "text/html"})

    assert response.status_code == 422
    assert "text/html" in response.headers["content-type"]
    assert "Part of that request was not valid." in response.text


@pytest.mark.asyncio
async def test_empty_filename_ajax_returns_422_envelope(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """A file part with no filename hits the route guard, answered as JSON."""
    slug = "import-ajax-editable"
    body, multipart_headers = _empty_filename_multipart()
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            content=body,
            headers={**multipart_headers, **_AJAX_HEADERS},
        )
        import_form = await client.get(_import_url(client, slug))

    assert response.status_code == 422
    assert response.json() == {"ok": False, "errors": ["Please choose a ZIP file to import."]}
    assert "Please choose a ZIP file to import." not in import_form.text


@pytest.mark.asyncio
async def test_empty_filename_without_ajax_redirects_with_flash(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """The new guard flashes and redirects plain posts with no chosen file."""
    slug = "import-ajax-editable"
    body, multipart_headers = _empty_filename_multipart()
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            content=body,
            headers=multipart_headers,
        )
        assert response.status_code == 303
        assert response.headers["location"] == f"http://testserver/c/{slug}/admin/problems/import"
        import_form = await client.get(response.headers["location"])

    assert "Please choose a ZIP file to import." in import_form.text


@pytest.mark.asyncio
async def test_non_editable_contest_ajax_returns_422_envelope(session: AsyncSession, uberadmin: UberAdmin) -> None:
    """The editability gate answers AJAX posts with the JSON error envelope."""
    slug = "import-ajax-running"
    async with await _client(session, uberadmin, editable=False) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", _valid_package(), "application/zip")},
            headers=_AJAX_HEADERS,
        )

    assert response.status_code == 422
    assert response.json() == {"ok": False, "errors": ["Contest is not editable."]}


@pytest.mark.asyncio
async def test_non_editable_contest_without_ajax_redirects_with_flash(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """The editability gate keeps its flash-and-redirect flow for plain posts."""
    slug = "import-ajax-running"
    async with await _client(session, uberadmin, editable=False) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", _valid_package(), "application/zip")},
        )
        assert response.status_code == 303
        assert response.headers["location"] == f"http://testserver/c/{slug}/admin/problems/import"
        import_form = await client.get(response.headers["location"])

    assert "Contest is not editable." in import_form.text


@pytest.mark.asyncio
async def test_a_checker_package_import_queues_its_candidate_compile_job(
    session: AsyncSession, uberadmin: UberAdmin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version-6 checker package stages a PENDING checker and enqueues it after the commit."""
    await _make_language(session, "python3", "Python 3")
    enqueue = AsyncMock()
    monkeypatch.setattr("web.routes.contest_admin_problem_io.enqueue_custom_validator_validation_job", enqueue)
    slug = "import-ajax-editable"
    async with await _client(session, uberadmin) as client:
        response = await client.post(
            _import_url(client, slug),
            files={"zip_file": ("problem.zip", checker_package_bytes("Web Checker"), "application/zip")},
            headers=_AJAX_HEADERS,
        )

    assert response.status_code == 200
    problem = (await session.execute(select(Problem).where(Problem.title == "Web Checker"))).scalar_one()
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    row = await session.scalar(select(ProblemCustomValidator).where(ProblemCustomValidator.problem_id == problem.id))
    assert row is not None and row.candidate_token is not None
    enqueue.assert_awaited_once()
    job = enqueue.await_args.args[1]
    assert (job.domain, job.problem_id, job.candidate_token) == ("contest", problem.id, row.candidate_token)
