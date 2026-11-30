#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Public samples of an output-checker problem on the Arena problem page.

They show like a standard problem's: full text, stacked, with the ZIP of the
public cases as the only download. A sample with no reference output shows its
input only, and the Output carries a note that it is reference data.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaCollection, ArenaProblem, ArenaTestCase
from arena.services import admin_problem_tc_service
from shared.enumerations import ArenaRole, ProblemValidatorType
from shared.services.testcase_files import get_testcase_path
from tests.arena.test_arena_problem_detail_routes import (
    _build_problem_detail_app,
    _create_enabled_problem,
    _create_user,
    _login_token,
)

ROOT = arena_settings.PROBLEM_TESTCASE_DIR


async def _cases(
    session: AsyncSession, problem: ArenaProblem, cases: list[tuple[str, bytes | None, bool]]
) -> list[int]:
    """Add ``(input, reference, is_sample)`` cases and set each reference on disk."""
    writers = []
    for index, (data, _reference, is_sample) in enumerate(cases, start=1):
        _tc, write_files = await admin_problem_tc_service.create_testcase(
            session,
            problem,
            input_content=data,
            output_content=f"public-{index}\n" if is_sample and index != 3 else "",
            is_sample=is_sample,
            testcase_dir=ROOT,
        )
        writers.append(write_files)
    await session.commit()
    for write_files in writers:
        write_files()
    for ordinal, (_data, reference, _is_sample) in enumerate(cases, start=1):
        path = get_testcase_path(problem.id, ordinal, "ref", ROOT)
        if reference is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(reference)
        await session.execute(
            ArenaTestCase.__table__.update()
            .where(ArenaTestCase.problem_id == problem.id, ArenaTestCase.ordinal == ordinal)
            .values(reference_size_bytes=None if reference is None else len(reference))
        )
    await session.commit()
    return list(range(1, len(cases) + 1))


_NOTE = "The checker may accept other valid outputs."


@pytest.mark.asyncio
async def test_checker_samples_show_in_full_like_standard_ones(session: AsyncSession) -> None:
    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="A", email="checker-sample@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, author, validator_type=ProblemValidatorType.OUTPUT_CHECKER)
    await _cases(
        session,
        problem,
        [
            ("1 2\n", b"3\n", True),
            ("x" * 5000, None, True),
            ("4\n", b"", True),
            ("secret\n", b"zz-secret-ref\n", False),
        ],
    )
    number = problem.arena_number
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, author)},
    ) as client:
        page = await client.get(f"/problems/{number}")
        old_download = await client.get(f"/problems/{number}/samples/1/input")

    assert page.status_code == 200
    html = page.text
    assert "x" * 5000 in html, "the full input, not a preview"
    assert html.count(">Input</div>") == 3
    assert html.count(">Output</div>") == 3
    assert html.count(_NOTE) == 3
    assert "zz-secret-ref" not in html and ">3\n</pre>" not in html
    assert "Download input" not in html and "/samples/" not in html
    assert "Download sample test cases" in html
    assert old_download.status_code == 404, "the per-file sample downloads are gone"


@pytest.mark.asyncio
async def test_the_collection_scoped_page_shows_the_samples(session: AsyncSession) -> None:
    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="A", email="checker-coll@test.example", role=ArenaRole.ARENA_JUDGE)
    collection = ArenaCollection(name="Checkers", slug="checkers")
    session.add(collection)
    await session.flush()
    problem = await _create_enabled_problem(session, author, validator_type=ProblemValidatorType.OUTPUT_CHECKER)
    problem.collection_id = collection.id
    await session.commit()
    await _cases(session, problem, [("1\n", b"reference-one\n", True)])
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, author)},
    ) as client:
        page = await client.get(f"/problems/c/checkers/{problem.arena_number}")
    assert page.status_code == 200
    assert ">public-1\n</pre>" in page.text and "reference-one" not in page.text
    assert _NOTE in page.text


@pytest.mark.asyncio
async def test_standard_samples_carry_no_checker_note(session: AsyncSession) -> None:
    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="A", email="std-sample@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, author)
    _tc, write_files = await admin_problem_tc_service.create_testcase(
        session, problem, input_content="1\n", output_content="one\n", is_sample=True, testcase_dir=ROOT
    )
    await session.commit()
    write_files()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, author)},
    ) as client:
        page = await client.get(f"/problems/{problem.arena_number}")
    assert ">one\n</pre>" in page.text
    assert page.text.count(">Output</div>") == 1
    assert _NOTE not in page.text


@pytest.mark.asyncio
async def test_the_participant_archives_exclude_all_references(session: AsyncSession) -> None:
    """Exposure: the sample ZIP and the public package of a checker problem, through their routes."""
    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="A", email="checker-archives@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, author, validator_type=ProblemValidatorType.OUTPUT_CHECKER)
    await _cases(
        session,
        problem,
        [("1 2\n", b"3\n", True), ("4\n", None, True), ("5\n", b"", True), ("secret\n", b"zz-secret-ref\n", False)],
    )
    number = problem.arena_number
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, author)},
    ) as client:
        samples = await client.get(f"/problems/{number}/sample-testcases.zip")
        package = await client.get(f"/problems/{number}/export")

    for response in (samples, package):
        assert response.status_code == 200, response.text[:300]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        outputs = {name: data for name, data in members.items() if name.endswith(".out")}
        assert not any(name.endswith(".ref") for name in members)
        assert sorted(outputs.values()) == [b"", b"public-1\n", b"public-2\n"], sorted(outputs)
        assert not any(b"zz-secret-ref" in data or data == b"secret\n" for data in members.values())


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("missing", ["in", "out"])
async def test_checker_sample_zip_returns_conflict_for_missing_file(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool, missing: str
) -> None:
    """Both ZIP build paths report missing files without exposing disk paths."""
    monkeypatch.setattr(arena_settings, "PUBLIC_PROBLEM_PACK_PATH", tmp_path if cached else None)
    app = _build_problem_detail_app(session)
    author = await _create_user(session, name="A", email="missing-sample@test.example", role=ArenaRole.ARENA_JUDGE)
    problem = await _create_enabled_problem(session, author, validator_type=ProblemValidatorType.OUTPUT_CHECKER)
    await _cases(session, problem, [("1\n", None, True)])
    get_testcase_path(problem.id, 1, missing, ROOT).unlink()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, author)},
    ) as client:
        response = await client.get(f"/problems/{problem.arena_number}/sample-testcases.zip")

    assert response.status_code == 409
    assert response.json() == {"detail": "A required sample test-case file is missing."}
    assert not list(tmp_path.rglob("*.zip"))
