#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""AJAX and no-JS contracts of the Arena problem ZIP import route.

The import form posts either as a plain browser form (303 redirects plus flash
messages) or through ``XMLHttpRequest`` (a JSON envelope the page's script
turns into navigation and inline errors). These tests pin both shapes for
success, validation failures, and the two ways the file can be missing.
"""

import io
import json
import zipfile
from unittest.mock import AsyncMock

import pytest
from _admin_problem_app import build_admin_app, create_user, login_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.error_handlers import register_error_handlers
from arena.models.arena_problems import ArenaProblem, ArenaProblemCustomValidator
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.imageprocessing_service import ImageProcessingService
from tests.shared._checker_package import checker_package_bytes
from tests.web.test_problem_import_service import _make_language

_AJAX_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def _empty_filename_multipart() -> tuple[bytes, dict[str, str]]:
    """Build a multipart body whose ``package`` file part has an empty filename.

    httpx encodes ``("", b"")`` as a plain form field, so the raw body is the
    only way to reach the route's missing-file guard with a file part.
    """
    boundary = "noca-test-boundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="package"; filename=""\r\n'
        "Content-Type: application/zip\r\n"
        "\r\n"
        "\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _valid_package() -> bytes:
    """Build a minimal importable package."""
    meta = {
        "title": "AJAX Imported Soma",
        "time_limit_ms": 1000,
        "memory_limit_kb": 262144,
        "pids_limit": 64,
        "statement_language": "en",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("problem.json", json.dumps(meta))
        archive.writestr("statement.md", "# Sum\n\nAdd two numbers.\n")
        archive.writestr("in/001.in", "1\n")
        archive.writestr("out/001.out", "1\n")
    return buffer.getvalue()


async def _imported_problem(session: AsyncSession) -> ArenaProblem | None:
    return (
        await session.execute(select(ArenaProblem).where(ArenaProblem.title == "AJAX Imported Soma"))
    ).scalar_one_or_none()


async def _app_and_client(session: AsyncSession, email: str) -> AsyncClient:
    app = build_admin_app(session)
    app.state.image_service = ImageProcessingService()
    register_error_handlers(app)
    judge = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
        cookies={"arena_access_token": login_token(app, judge)},
    )


@pytest.mark.asyncio
async def test_import_success_ajax_returns_redirect_envelope(session: AsyncSession) -> None:
    """An AJAX import answers JSON and keeps the flashes for the edit page."""
    async with await _app_and_client(session, "ajax-ok@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            files={"package": ("problem.zip", _valid_package(), "application/zip")},
            headers=_AJAX_HEADERS,
        )

        assert response.status_code == 200
        problem = await _imported_problem(session)
        assert problem is not None
        assert response.json() == {
            "ok": True,
            "redirect_to": f"http://testserver/admin/problems/{problem.id}/edit",
        }
        # Success flashes are still recorded: the edit page shows them after
        # the client-side navigation.
        edit_page = await client.get(response.json()["redirect_to"])

    assert edit_page.status_code == 200
    assert "imported (disabled)" in edit_page.text


@pytest.mark.asyncio
async def test_import_success_without_ajax_still_redirects(session: AsyncSession) -> None:
    """Regression: a plain browser post keeps the 303-to-edit-page flow."""
    async with await _app_and_client(session, "ajax-reg@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            files={"package": ("problem.zip", _valid_package(), "application/zip")},
        )

    assert response.status_code == 303
    problem = await _imported_problem(session)
    assert problem is not None
    assert response.headers["location"] == f"http://testserver/admin/problems/{problem.id}/edit"


@pytest.mark.asyncio
async def test_invalid_zip_ajax_returns_422_envelope(session: AsyncSession) -> None:
    """An unreadable archive answers the AJAX error envelope with no flash."""
    async with await _app_and_client(session, "ajax-bad@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            files={"package": ("problem.zip", b"this is not a zip", "application/zip")},
            headers=_AJAX_HEADERS,
        )
        import_form = await client.get("/admin/problems/import")

    assert response.status_code == 422
    assert response.json() == {"ok": False, "errors": ["Invalid ZIP file."]}
    assert "Invalid ZIP file." not in import_form.text


@pytest.mark.asyncio
async def test_invalid_zip_without_ajax_redirects_with_flash(session: AsyncSession) -> None:
    """A plain browser post of a bad archive flashes the error on the form."""
    async with await _app_and_client(session, "ajax-bad2@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            files={"package": ("problem.zip", b"this is not a zip", "application/zip")},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "http://testserver/admin/problems/import"
        import_form = await client.get(response.headers["location"])

    assert "Invalid ZIP file." in import_form.text


@pytest.mark.asyncio
async def test_missing_file_part_ajax_returns_422_envelope(session: AsyncSession) -> None:
    """No ``package`` part at all is a validation failure answered as JSON."""
    async with await _app_and_client(session, "ajax-none@test.example") as client:
        response = await client.post("/admin/problems/import", headers=_AJAX_HEADERS)

    assert response.status_code == 422
    body = response.json()
    assert body["ok"] is False
    assert len(body["errors"]) == 1
    # The shared validation handler stays generic: no field names leak.
    assert "package" not in body["errors"][0]


@pytest.mark.asyncio
async def test_missing_file_part_without_ajax_keeps_the_neutral_page(session: AsyncSession) -> None:
    """Without AJAX the validation handler still renders the neutral 422 page."""
    async with await _app_and_client(session, "ajax-none2@test.example") as client:
        response = await client.post("/admin/problems/import", headers={"Accept": "text/html"})

    assert response.status_code == 422
    assert "text/html" in response.headers["content-type"]
    assert "Part of that request was not valid." in response.text


@pytest.mark.asyncio
async def test_empty_filename_ajax_returns_422_envelope(session: AsyncSession) -> None:
    """A file part with no filename hits the route guard, answered as JSON."""
    body, multipart_headers = _empty_filename_multipart()
    async with await _app_and_client(session, "ajax-empty@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            content=body,
            headers={**multipart_headers, **_AJAX_HEADERS},
        )
        import_form = await client.get("/admin/problems/import")

    assert response.status_code == 422
    assert response.json() == {"ok": False, "errors": ["Please choose a ZIP file to import."]}
    assert "Please choose a ZIP file to import." not in import_form.text


@pytest.mark.asyncio
async def test_empty_filename_without_ajax_redirects_with_flash(session: AsyncSession) -> None:
    """The same guard keeps its flash-and-redirect flow for plain posts."""
    body, multipart_headers = _empty_filename_multipart()
    async with await _app_and_client(session, "ajax-empty2@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            content=body,
            headers=multipart_headers,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "http://testserver/admin/problems/import"
        import_form = await client.get(response.headers["location"])

    assert "Please choose a ZIP file to import." in import_form.text


@pytest.mark.asyncio
async def test_a_checker_package_import_queues_its_candidate_compile_job(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version-6 checker package stages a PENDING checker and enqueues it after the commit."""
    await _make_language(session, "python3", "Python 3")
    enqueue = AsyncMock()
    monkeypatch.setattr("arena.routes.admin_problem_io.enqueue_custom_validator_validation_job", enqueue)
    async with await _app_and_client(session, "ajax-checker@test.example") as client:
        response = await client.post(
            "/admin/problems/import",
            files={"package": ("problem.zip", checker_package_bytes("Arena Checker"), "application/zip")},
            headers=_AJAX_HEADERS,
        )

    assert response.status_code == 200
    problem = (await session.execute(select(ArenaProblem).where(ArenaProblem.title == "Arena Checker"))).scalar_one()
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    row = await session.scalar(
        select(ArenaProblemCustomValidator).where(ArenaProblemCustomValidator.problem_id == problem.id)
    )
    assert row is not None and row.candidate_token is not None
    enqueue.assert_awaited_once()
    job = enqueue.await_args.args[1]
    assert (job.domain, job.problem_id, job.candidate_token) == ("arena", problem.id, row.candidate_token)
