#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public samples of an output-checker problem on the Contest problem page.

They show like a standard problem's: full text, stacked, with the ZIP of the
public cases as the only download. A sample with no reference output shows its
input only, and the Output carries a note that it is reference data.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ProblemValidatorType, RoleEnum
from shared.services.testcase_files import save_testcase_files, save_testcase_reference
from tests.conftest import _make_user
from tests.web.test_contest_problem_detail_route import _build_detail_app
from web.config import settings
from web.dependencies import ContestContext
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.models.users import UberAdmin, User
from web.services.problem_service.files import save_md_statement, save_problem_statement

ROOT = settings.PROBLEM_TESTCASE_DIR


def _app(session: AsyncSession, contest: Contest, actor: UberAdmin | User) -> FastAPI:
    """The problem-page app (page, print and package routes) for ``actor``."""
    return _build_detail_app(ContestContext(contest=contest, session=session, actor=actor))


async def _problem(
    session: AsyncSession,
    contest: Contest,
    cases: list[tuple[bytes, bytes | None, bool, str | None]],
    *,
    strategy: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER,
) -> str:
    """Create problem A with ``(input, reference, is_sample, explanation)`` cases."""
    problem = Problem(contest_id=contest.id, title="Checker", ordinal=1, color="#2f9e41", validator_type=strategy)
    session.add(problem)
    await session.flush()
    for ordinal, (data, reference, is_sample, explanation) in enumerate(cases, start=1):
        checker = strategy is ProblemValidatorType.OUTPUT_CHECKER
        output = (f"public-{ordinal}\n".encode() if ordinal != 3 else b"") if is_sample else None
        in_size, out_size = save_testcase_files(problem.id, ordinal, data, output if checker else reference, ROOT)
        reference_size = (
            save_testcase_reference(problem.id, ordinal, reference, ROOT) if checker and reference is not None else None
        )
        session.add(
            ProblemTestCase(
                problem_id=problem.id,
                ordinal=ordinal,
                is_sample=is_sample,
                explanation=explanation,
                input_size_bytes=in_size,
                output_size_bytes=out_size,
                reference_size_bytes=reference_size,
            )
        )
    await session.commit()
    return problem.id


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


_NOTE = "The checker may accept other valid outputs."


@pytest.mark.asyncio
async def test_checker_samples_show_in_full_like_standard_ones(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    await _problem(
        session,
        running_contest,
        [
            (b"1 2\n", b"3\n", True, None),
            (b"x" * 5000, None, True, None),
            (b"4\n", b"", True, None),
            (b"secret\n", b"secret-ref\n", False, None),
        ],
    )
    slug = running_contest.login_slug
    async with _client(_app(session, running_contest, uberadmin)) as client:
        page = await client.get(f"/c/{slug}/problems/A")
        old_download = await client.get(f"/c/{slug}/problems/A/samples/1/input")

    assert page.status_code == 200
    html = page.text
    assert "x" * 5000 in html, "the full input, not a preview"
    assert html.count(">Input</div>") == 3
    assert html.count(">Output</div>") == 3
    assert html.count(_NOTE) == 3
    assert "secret-ref" not in html and ">3\n</pre>" not in html
    assert "Download input" not in html and "/samples/" not in html
    assert old_download.status_code == 404, "the per-file sample downloads are gone"


@pytest.mark.asyncio
async def test_standard_samples_carry_no_checker_note(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    await _problem(session, running_contest, [(b"1\n", b"one\n", True, None)], strategy=ProblemValidatorType.STANDARD)
    async with _client(_app(session, running_contest, uberadmin)) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/problems/A")

    assert "one\n" in page.text
    assert page.text.count(">Output</div>") == 1
    assert _NOTE not in page.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statement", "explanation"),
    [("none", "Because **one**."), ("pdf", "Because **one**."), ("pdf", None)],
    ids=["no-statement", "pdf-statement", "pdf-control"],
)
async def test_a_markdown_explanation_loads_the_markdown_vendors(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, statement: str, explanation: str | None
) -> None:
    """F20: a sample's explanation alone loads the vendors, even beside a PDF statement."""
    problem_id = await _problem(session, running_contest, [(b"1\n", b"1\n", True, explanation)])
    if statement == "pdf":
        save_problem_statement(problem_id, b"%PDF-1.4\n%%EOF\n", settings.PROBLEM_STATEMENT_DIR)
    async with _client(_app(session, running_contest, uberadmin)) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/problems/A")
    assert page.status_code == 200
    assert ('type="application/pdf"' in page.text) is (statement == "pdf")
    assert ("marked.min.js" in page.text) is (explanation is not None)
    assert ("purify.min.js" in page.text) is (explanation is not None)
    if explanation is not None:
        # The shared pipeline renders this element: the class binds it to the entity-escaped source.
        assert f'<div class="noca-tc-explanation noca-markdown" data-noca-markdown>{explanation}</div>' in page.text


@pytest.mark.asyncio
async def test_print_excludes_private_references(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    await _problem(
        session,
        running_contest,
        [(b"in-a\n", b"ref-a\n", True, None), (b"in-b\n", None, True, None), (b"in-c\n", b"", True, None)],
    )
    async with _client(_app(session, running_contest, uberadmin)) as client:
        page = await client.get(f"/c/{running_contest.login_slug}/problems/A/print")
    assert page.status_code == 200
    assert "in-b" in page.text and "public-1" in page.text and "ref-a" not in page.text
    assert page.text.count(">Output</div>") == 3


@pytest.mark.asyncio
async def test_the_participant_package_excludes_all_references(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """Exposure: the contestant-facing package of a checker problem, through its route."""
    team = _make_user(session, running_contest, uberadmin, "team_pkg", "Team Package", RoleEnum.TEAM)
    await session.flush()
    problem_id = await _problem(
        session,
        running_contest,
        [
            (b"1 2\n", b"3\n", True, None),
            (b"4\n", None, True, None),
            (b"5\n", b"", True, None),
            (b"secret\n", b"zz-secret-ref\n", False, None),
        ],
    )
    save_md_statement(problem_id, "# Checker\n", settings.PROBLEM_STATEMENT_DIR)
    async with _client(_app(session, running_contest, team)) as client:
        response = await client.get(f"/c/{running_contest.login_slug}/problems/A/export")
    assert response.status_code == 200, response.text[:300]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    assert not any(name.endswith(".ref") for name in members)
    outputs = sorted(data for name, data in members.items() if name.endswith(".out"))
    assert outputs == [b"", b"public-1\n", b"public-2\n"]
    assert not any(b"zz-secret-ref" in data or data == b"secret\n" for data in members.values())
