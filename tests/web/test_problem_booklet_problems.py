#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The problem booklet's problem parts and A4 assembly (#269).

Contract: problems follow in label order; a Markdown statement is one render
job carrying the statement, figure, limits (only when the contest shows them),
and public samples; an uploaded PDF statement is its own part, followed by a
render job with the rest of the problem; an interactive problem prints its
visible sample interactions instead of test cases; uploaded pages of any size
are fitted to A4 when the booklet is assembled.
"""

from __future__ import annotations

import base64
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pypdf import PageObject, PdfReader, PdfWriter
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ProblemValidatorType
from shared.services.render_spool import RenderSpool, RenderTemplate
from shared.services.testcase_files import save_testcase_files, save_testcase_reference
from web.models.contest import Contest
from web.models.problem import Problem, ProblemSampleInteraction, ProblemTestCase
from web.services.problem_booklet import write_booklet
from web.services.problem_booklet.parts import BookletPart
from web.services.problem_booklet.pdf_pages import A4_HEIGHT, A4_WIDTH, fit_to_a4
from web.services.problem_booklet.problems import problem_parts
from web.services.problem_service import get_md_statement_path, get_statement_path, get_testcase_path

pytestmark = pytest.mark.asyncio

# A 1x1 transparent PNG.
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")


def _pdf(width: float, height: float, pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=width, height=height)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def _problem(session: AsyncSession, contest: Contest, ordinal: int, title: str, **values: object) -> Problem:
    problem = Problem(
        contest_id=contest.id,
        title=title,
        ordinal=ordinal,
        color="#1a2b3c",
        validator_type=values.pop("validator_type", ProblemValidatorType.STANDARD),
        **values,
    )
    session.add(problem)
    await session.flush()
    return problem


async def _sample(
    session: AsyncSession, problem: Problem, testcase_dir: Path, ordinal: int, *, sample: bool = True
) -> None:
    session.add(
        ProblemTestCase(problem_id=problem.id, ordinal=ordinal, is_sample=sample, explanation=f"Why **{ordinal}**")
    )
    for ext, text in (("in", f"in {ordinal}\n"), ("out", f"out {ordinal}\n")):
        path = get_testcase_path(problem.id, ordinal, ext, testcase_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    await session.flush()


async def _parts(session: AsyncSession, contest: Contest, tmp_path: Path) -> list[BookletPart]:
    # Reload the problems with the rows added after they were created.
    session.expire_all()
    await session.refresh(contest)
    return await problem_parts(
        session, contest, [], statement_dir=tmp_path / "statements", testcase_dir=tmp_path / "testcases"
    )


@pytest.fixture
def dirs(tmp_path: Path) -> Path:
    (tmp_path / "statements").mkdir()
    (tmp_path / "testcases").mkdir()
    return tmp_path


async def test_markdown_statement_is_one_render_job(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    problem = await _problem(
        session,
        running_contest,
        1,
        "Soma",
        author="Ana",
        problem_image_base64=base64.b64encode(PNG).decode(),
        problem_image_mime="image/png",
        problem_image_caption="Figura 1",
    )
    get_md_statement_path(problem.id, dirs / "statements").write_text("Some $a+b$.", encoding="utf-8")
    await _sample(session, problem, dirs / "testcases", 1)
    await _sample(session, problem, dirs / "testcases", 2, sample=False)

    [part] = await _parts(session, running_contest, dirs)

    assert part.label == "Problem A"
    assert part.spec is not None and part.spec.template is RenderTemplate.PROBLEM
    assert part.spec.markdown == "Some $a+b$."
    data = part.spec.data
    assert (data["label"], data["title"], data["author"], data["statement"]) == ("A", "Soma", "Ana", "markdown")
    assert data["samples"] == [{"input": "in 1\n", "output": "out 1\n", "explanation": "Why **1**"}]
    assert data["image"] == {"name": "figure.png", "caption": "Figura 1"}
    assert part.spec.images == {"figure.png": PNG}


async def test_a_checker_booklet_excludes_private_references(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    """Present, absent and empty references through the booklet producer (#13)."""
    problem = await _problem(session, running_contest, 1, "Checker", validator_type=ProblemValidatorType.OUTPUT_CHECKER)
    get_md_statement_path(problem.id, dirs / "statements").write_text("Check.", encoding="utf-8")
    for ordinal, reference, sample in ((1, b"3\n", True), (2, None, True), (3, b"", True), (4, b"zz-secret\n", False)):
        session.add(ProblemTestCase(problem_id=problem.id, ordinal=ordinal, is_sample=sample))
        output = f"public {ordinal}\n".encode() if sample else None
        save_testcase_files(problem.id, ordinal, f"in {ordinal}\n".encode(), output, dirs / "testcases")
        if reference is not None:
            save_testcase_reference(problem.id, ordinal, reference, dirs / "testcases")
    await session.flush()

    [part] = await _parts(session, running_contest, dirs)

    assert part.spec is not None
    assert [(sample["input"], sample["output"]) for sample in part.spec.data["samples"]] == [
        ("in 1\n", "public 1\n"),
        ("in 2\n", "public 2\n"),
        ("in 3\n", "public 3\n"),
    ]
    assert "zz-secret" not in str(part.spec.manifest())


async def test_pdf_statement_is_inserted_before_its_samples(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    problem = await _problem(session, running_contest, 2, "Grafo")
    get_statement_path(problem.id, dirs / "statements").write_bytes(_pdf(612, 792))
    await _sample(session, problem, dirs / "testcases", 1)

    statement, samples = await _parts(session, running_contest, dirs)

    assert statement.label == "Problem B statement (PDF)"
    assert statement.pdf_path == get_statement_path(problem.id, dirs / "statements")
    assert samples.label == "Problem B samples"
    assert samples.spec is not None and samples.spec.data["statement"] == "pdf"
    assert samples.spec.markdown == ""


async def test_problems_follow_label_order_and_missing_statements_print_a_note(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    await _problem(session, running_contest, 2, "Second")
    await _problem(session, running_contest, 1, "First")

    parts = await _parts(session, running_contest, dirs)

    assert [part.label for part in parts] == ["Problem A", "Problem B"]
    assert all(part.spec is not None and part.spec.data["statement"] == "none" for part in parts)


async def test_interactive_problem_prints_visible_interactions(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    problem = await _problem(session, running_contest, 1, "Guess", validator_type=ProblemValidatorType.INTERACTIVE)
    transcript = {"lines": [{"dir": "validator", "line": "10"}, {"dir": "user", "line": "5"}], "truncated": False}
    session.add(ProblemSampleInteraction(problem_id=problem.id, ordinal=1, transcript=transcript, explanation="Half"))
    session.add(
        ProblemSampleInteraction(
            problem_id=problem.id, ordinal=2, transcript=transcript, explanation=None, hidden_at=datetime.now(UTC)
        )
    )
    await session.flush()

    [part] = await _parts(session, running_contest, dirs)

    assert part.spec is not None
    assert part.spec.data["interactive"] is True
    assert part.spec.data["samples"] == []
    assert part.spec.data["interactions"] == [{"ordinal": 1, "transcript": transcript, "explanation": "Half"}]


async def test_limits_print_only_when_the_contest_shows_them(
    session: AsyncSession, running_contest: Contest, dirs: Path
) -> None:
    from tests.web.test_problem_booklet import _language

    await _problem(session, running_contest, 1, "Limits", time_limit_ms=2500)
    language = _language()

    running_contest.show_limits = True
    [shown] = await problem_parts(
        session,
        running_contest,
        [language],
        statement_dir=dirs / "statements",
        testcase_dir=dirs / "testcases",
    )
    running_contest.show_limits = False
    [hidden] = await problem_parts(
        session,
        running_contest,
        [language],
        statement_dir=dirs / "statements",
        testcase_dir=dirs / "testcases",
    )

    assert shown.spec is not None and shown.spec.data["limits"][0]["time_limit_ms"] == 2500
    assert shown.spec.data["limits"][0]["language"] == "C (GCC, C17)"
    assert hidden.spec is not None and hidden.spec.data["limits"] == []


# ── A4 assembly ──────────────────────────────────────────────────────────────


def _size(page: PageObject) -> tuple[int, int]:
    return round(float(page.mediabox.width)), round(float(page.mediabox.height))


@pytest.mark.parametrize(("width", "height"), [(612, 792), (842, 595), (1000, 1000)])
async def test_any_page_size_is_fitted_to_a4(width: float, height: float) -> None:
    page = PdfReader(io.BytesIO(_pdf(width, height))).pages[0]
    assert _size(fit_to_a4(page)) == (round(A4_WIDTH), round(A4_HEIGHT))


async def test_an_a4_page_is_kept_as_it_is() -> None:
    page = PdfReader(io.BytesIO(_pdf(A4_WIDTH, A4_HEIGHT))).pages[0]
    assert fit_to_a4(page) is page


async def test_booklet_merges_rendered_and_uploaded_parts_on_a4(tmp_path: Path) -> None:
    from shared.services.render_spool import RenderJobSpec

    spool = RenderSpool(tmp_path / "spool")
    rendered = BookletPart("Cover", spec=RenderJobSpec(RenderTemplate.COVER, fields={"title": "x"}))
    assert rendered.render_hash is not None
    spool.publish_pdf(rendered.render_hash, _pdf(A4_WIDTH, A4_HEIGHT))
    letter = tmp_path / "statement.pdf"
    letter.write_bytes(_pdf(612, 792, pages=2))
    destination = tmp_path / "booklet.pdf"

    await write_booklet(
        spool, [rendered, BookletPart("Problem A statement (PDF)", pdf_path=letter)], destination, title="T"
    )

    pages = PdfReader(destination).pages
    assert len(pages) == 3
    assert {_size(page) for page in pages} == {(round(A4_WIDTH), round(A4_HEIGHT))}
    # The cover is unnumbered; numbering starts at 1 on the next page and runs
    # through the uploaded statement's pages.
    assert [page.extract_text().strip() for page in pages] == ["", "1", "2"]
