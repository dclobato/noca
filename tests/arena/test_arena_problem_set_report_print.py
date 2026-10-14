#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Printable problem set report: job content, real PDF, and delivery.

Covers arena.services.problem_set_report_print_service, the renderer's
``problem_set_report`` template, and
GET /classes/{class_id}/problem-sets/{set_id}/report/print.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.models.arena_users import ArenaUser
from arena.services import arena_problem_set_service
from arena.services import problem_set_report_print_service as service
from arena.services.arena_class_service import create_class
from arena.services.arena_problem_set_management_service import (
    ReportProblemColumn,
    ReportStudentRow,
    TeacherProblemSetReport,
)
from arena.version import APP_VERSION
from renderer.browser import PdfPrinter
from renderer.page import build_page
from renderer.worker import _with_footer
from shared.enumerations import ArenaRole
from shared.services.render_spool import RenderJobSpec, RenderSpool, RenderTemplate
from tests.arena.test_arena_classes_routes import (
    TODAY,
    _build_app,
    _create_problem,
    _create_user,
    _enroll,
    _token,
)

pytestmark = pytest.mark.asyncio

_STARTS = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
_DEADLINE = datetime(2026, 3, 8, 23, 55, tzinfo=UTC)


def _report(
    *rows: tuple[str, tuple[str | None, ...]],
    problem_count: int,
    snapshot: bool = False,
    deadline: datetime | None = _DEADLINE,
) -> TeacherProblemSetReport:
    students = tuple(
        ReportStudentRow(
            user_id=f"user-{index}",
            user_name=name,
            verdicts=verdicts,
            snapshot_rating=(100 + index) if snapshot else None,
            avatar_revision=0,
        )
        for index, (name, verdicts) in enumerate(rows)
    )
    return TeacherProblemSetReport(
        set_id="set",
        name="Week <1>",
        description="Lists & loops",
        starts_on=_STARTS,
        deadline=deadline,
        problems=tuple(
            ReportProblemColumn(problem_id=f"problem-{index}", arena_number=1001 + index)
            for index in range(problem_count)
        ),
        students=students,
        snapshot_available=snapshot,
        no_ac_student_count=sum(1 for row in students if "AC" not in row.verdicts),
        no_submission_student_count=sum(1 for row in students if all(verdict is None for verdict in row.verdicts)),
    )


def _spec(report: TeacherProblemSetReport, *, zone: str = "UTC") -> RenderJobSpec:
    return service.build_report_print_spec(
        report,
        class_name="Class & Co",
        brand_name="NOCA Arena",
        format_time=lambda moment: f"{moment:%Y-%m-%d %H:%M} {zone}",
    )


async def test_job_carries_the_context_the_progress_figures_and_the_matrix() -> None:
    spec = _spec(
        _report(
            ("Ada <L>", ("AC", "AC", "AC")),
            ("Bia", ("AC", "WA", None)),
            ("Caio", ("TLE", None, None)),
            ("Davi", (None, None, None)),
            problem_count=3,
            snapshot=True,
        )
    )

    assert spec.template is RenderTemplate.PROBLEM_SET_REPORT
    assert spec.fields == {"title": "NOCA Arena - Week <1> - Class & Co"}
    assert spec.footer_credit == f"Powered by NOCA Arena v{APP_VERSION}"
    assert spec.number_pages is True
    data = spec.data
    assert {key: data[key] for key in ("set", "class", "description", "starts", "due", "snapshot")} == {
        "set": "Week <1>",
        "class": "Class & Co",
        "description": "Lists & loops",
        "starts": "2026-03-01 12:00 UTC",
        "due": "2026-03-08 23:55 UTC",
        "snapshot": True,
    }
    assert data["summary"] == {
        "students": 4,
        "no_submissions": 1,
        "no_ac": 2,
        "submitted_no_ac": 1,
        "with_ac": 2,
        "complete": 1,
    }
    assert data["problems"] == [1001, 1002, 1003]
    assert data["accepted"] == [2, 1, 1]
    assert data["students"][1] == {
        "name": "Bia",
        "snapshot": 101,
        "ac_rate": "33.3%",
        "sub_rate": "66.7%",
        "verdicts": ["AC", "WA", None],
    }
    assert [row["ac_rate"] for row in data["students"]] == ["100.0%", "33.3%", "0.0%", "0.0%"]


async def test_job_of_an_open_set_without_problems_has_no_deadline_and_no_complete_students() -> None:
    data = _spec(_report(("Ada", ()), problem_count=0, deadline=None)).data

    assert data["due"] is None
    assert data["summary"]["complete"] == 0
    assert data["students"][0]["ac_rate"] == "0.0%"
    assert data["accepted"] == []


@pytest.mark.parametrize(
    ("problem_count", "orientation"),
    [(0, "portrait"), (7, "portrait"), (8, "landscape"), (30, "landscape")],
)
async def test_paper_orientation_follows_the_problem_count(problem_count: int, orientation: str) -> None:
    assert service.report_orientation(problem_count) == orientation
    row = ("Ada", tuple("AC" for _ in range(problem_count)))
    assert _spec(_report(row, problem_count=problem_count)).data["orientation"] == orientation


async def test_cache_key_follows_the_content_and_the_viewer_time_zone() -> None:
    def report(verdict: str) -> TeacherProblemSetReport:
        return _report(("Ada", (verdict,)), problem_count=1)

    assert _spec(report("WA")).render_hash == _spec(report("WA")).render_hash
    assert _spec(report("WA")).render_hash != _spec(report("AC")).render_hash
    assert _spec(report("WA")).render_hash != _spec(report("WA"), zone="BRT").render_hash


@pytest.mark.parametrize(("problem_count", "page_size"), [(7, (595, 842)), (8, (842, 595))])
async def test_real_pdf_turns_the_paper_and_keeps_every_student(
    tmp_path: Path, problem_count: int, page_size: tuple[int, int]
) -> None:
    verdicts = tuple("AC" if index % 2 else "WA" for index in range(problem_count))
    rows = [(f"Student {index:03d}", verdicts) for index in range(70)]
    rows[0] = ("<script>alert(1)</script>", tuple(None for _ in range(problem_count)))
    spec = _spec(_report(*rows, problem_count=problem_count, snapshot=True))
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
        (round(float(page.mediabox.width)), round(float(page.mediabox.height))) == page_size for page in reader.pages
    )
    assert all(f"Powered by NOCA Arena v{APP_VERSION}" in page for page in texts)
    for expected in [
        "Week <1>",
        "Class & Co",
        "Lists & loops",
        "Starts 2026-03-01 12:00 UTC",
        "Due 2026-03-08 23:55 UTC",
        f"70 students across {problem_count} problems",
        "Student progress",
        "with no submissions",
        "with 100% AC",
        "Student matrix",
        "Snapshot rating",
        "<script>alert(1)</script>",
        "Student 001",
        "Student 069",
        "AC per problem",
    ]:
        assert expected in text, expected
    assert "Follow-up groups" not in text
    # The four progress figures share the first page with the header.
    assert texts[0].index("Student progress") < texts[0].index("with 100% AC") < texts[0].index("Student matrix")
    # The matrix header, with its problem numbers, repeats on every page it spills onto.
    assert all("1001" in page for page in texts)


@dataclass
class _Scene:
    """A class with one problem set, its teacher, an enrolled student and an admin."""

    teacher: ArenaUser
    student: ArenaUser
    admin: ArenaUser
    class_id: str
    set_id: str

    def url(self, *, class_id: str | None = None) -> str:
        return f"/classes/{class_id or self.class_id}/problem-sets/{self.set_id}/report"


async def _scene(session: AsyncSession, *, enroll: bool = True) -> _Scene:
    teacher = await _create_user(session, name="Judge", email="judge-print@test.example", role=ArenaRole.ARENA_JUDGE)
    student = await _create_user(session, name="Student", email="student-print@test.example", role=ArenaRole.ARENA_USER)
    admin = await _create_user(session, name="Admin", email="admin-print@test.example", role=ArenaRole.ARENA_ADMIN)
    arena_class = await create_class(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        name="Class Print",
        starts_on=TODAY,
        finishes_on=TODAY + timedelta(days=10),
    )
    if enroll:
        await _enroll(session, arena_class.id, student.id)
    problems = [await _create_problem(session, teacher, title=f"Problem {index}") for index in range(2)]
    problem_set = await arena_problem_set_service.create_problem_set(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=arena_class.id,
        name="Week print",
    )
    await arena_problem_set_service.add_problems_to_set(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        set_id=problem_set.id,
        refs=[problem.id for problem in problems],
    )
    await session.commit()
    return _Scene(teacher=teacher, student=student, admin=admin, class_id=arena_class.id, set_id=problem_set.id)


def _client(session: AsyncSession, user: ArenaUser | None) -> AsyncClient:
    app = _build_app(session)
    # The route only hands the runtime to the patched ensure_report_pdf; without
    # an ``eval`` the rate limiter keeps to its process-local counter.
    app.state.valkey_runtime = SimpleNamespace()
    cookies = {"arena_access_token": _token(app, user)} if user is not None else None
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", cookies=cookies)


@pytest.mark.parametrize("enroll", [True, False])
async def test_report_page_links_to_its_pdf_only_when_there_are_students(session: AsyncSession, enroll: bool) -> None:
    scene = await _scene(session, enroll=enroll)
    async with _client(session, scene.teacher) as client:
        page = await client.get(scene.url())

    assert page.status_code == 200
    assert (f'href="http://test{scene.url()}/print"' in page.text) is enroll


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
    import arena.routes.problem_sets_report as route

    scene = await _scene(session)
    monkeypatch.setattr(settings, "SPOOL_DIR", None if scenario == "unconfigured" else tmp_path)
    pdf_path = tmp_path / "print.pdf"
    pdf_path.write_bytes(b"%PDF-report-test")
    ensure = AsyncMock(return_value=pdf_path)
    if scenario == "failure":
        ensure.side_effect = service.ProblemSetReportPrintError("Temporarily unavailable")
    if scenario == "spool_error":
        ensure.side_effect = FileNotFoundError("/data/render_spool/jobs")
    monkeypatch.setattr(route, "ensure_report_pdf", ensure)
    viewer = {"admin": scene.admin, "student": scene.student}.get(scenario, scene.teacher)
    url = scene.url(class_id="00000000-0000-0000-0000-000000000000") if scenario == "other_class" else scene.url()

    async with _client(session, viewer) as client:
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
        assert response.content == b"%PDF-report-test"
        spec = ensure.await_args.args[2]
        assert spec.template is RenderTemplate.PROBLEM_SET_REPORT
        assert spec.data["set"] == "Week print"
        assert spec.data["class"] == "Class Print"
        assert spec.data["orientation"] == "portrait"
        assert [row["name"] for row in spec.data["students"]] == ["Student"]
        assert spec.data["students"][0]["verdicts"] == [None, None]
    elif expected in (403, 404) or scenario == "unconfigured":
        ensure.assert_not_awaited()
    else:
        assert response.headers["retry-after"] == "5"
        # Both failures must reach the log: the viewer only sees a short 503.
        assert any(record.name == "arena.routes.problem_sets_report" for record in caplog.records)
        if scenario == "spool_error":
            assert response.json()["detail"] == "The problem set report PDF is temporarily unavailable."


async def test_print_route_redirects_guests_to_login(session: AsyncSession) -> None:
    scene = await _scene(session)
    async with _client(session, None) as client:
        response = await client.get(f"{scene.url()}/print")

    assert response.status_code in (302, 303, 307)
    assert "/login" in response.headers["location"]
