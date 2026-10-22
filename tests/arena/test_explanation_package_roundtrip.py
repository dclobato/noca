#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rich local-only explanations survive actual cross-domain import/export."""

import io
import zipfile
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.services import admin_problem_service
from shared.services.imageprocessing_service import ImageProcessingService
from tests.arena.test_admin_problem_io import _export_zip, _import_zip, _make_author
from tests.arena.test_problem_package_cross_module import _standard_package
from tests.web.test_problem_import_service import _make_contest, export_bytes, import_problem_from_zip
from web.config import settings as web_settings
from web.models.users import UberAdmin
from web.services.problem_service import get_language_limits_map, get_problem_in_contest

_SOURCE = (
    "**Solução** $x^2$\n\n::: align center\n\nReason.\n\n```mermaid\ngraph TD; A-->B\n```\n\n`https://example.org`"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["web", "arena"])
async def test_local_explanations_cross_modules_and_public_export(
    session: AsyncSession, uberadmin: UberAdmin, origin: str
) -> None:
    """Public cases carry exact source; secret explanations never enter public ZIPs."""
    author = await _make_author(session)
    contest = await _make_contest(session, created_by_uberadmin_id=uberadmin.id)
    await session.commit()
    source = io.BytesIO(_standard_package())
    with zipfile.ZipFile(source) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    # Version-2 packages derive public samples from problem.json's sample_testcases.
    import json

    metadata = json.loads(members["problem.json"])
    metadata["sample_testcases"] = [1]
    members["problem.json"] = json.dumps(metadata).encode()
    members |= {
        "explanation/001.txt": _SOURCE.encode(),
        "in/002.in": b"secret",
        "out/002.out": b"output",
        "explanation/002.txt": b"**Secret reason**",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    package_bytes = buffer.getvalue()
    for domain in [origin, "arena" if origin == "web" else "web", origin]:
        if domain == "arena":
            result = await _import_zip(
                session,
                zip_bytes=package_bytes,
                caller_id=author.id,
                image_service=ImageProcessingService(),
                testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
            )
            problem = await admin_problem_service.get_problem(
                session, result.problem.id, caller_id=author.id, is_admin=True
            )
            assert problem is not None
            package_bytes = _export_zip(problem, author.nome, arena_settings.PROBLEM_TESTCASE_DIR)
            public = _export_zip(problem, author.nome, arena_settings.PROBLEM_TESTCASE_DIR, profile="public")
        else:
            result = await import_problem_from_zip(
                session,
                contest,
                package_bytes,
                web_settings.PROBLEM_TESTCASE_DIR,
                web_settings.PROBLEM_STATEMENT_DIR,
                ImageProcessingService(),
            )
            problem = await get_problem_in_contest(session, contest, result.problem.id)
            assert problem is not None
            limits = await get_language_limits_map(session, problem)
            package_bytes = export_bytes(problem, limits)
            public = export_bytes(problem, limits, profile="public")
        assert [case.explanation for case in problem.test_cases] == [_SOURCE, "**Secret reason**"]
        with zipfile.ZipFile(io.BytesIO(package_bytes)) as archive:
            assert archive.read("explanation/0001.txt") == _SOURCE.encode()
            assert archive.read("explanation/0002.txt") == b"**Secret reason**"
        with zipfile.ZipFile(io.BytesIO(public)) as archive:
            assert archive.read("explanation/0001.txt") == _SOURCE.encode()
            assert "explanation/0002.txt" not in archive.namelist()


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["web", "arena"])
@pytest.mark.parametrize("explanation", ["https://external.example", "![image](/local.png)", "<b>HTML</b>"])
async def test_disallowed_explanation_refuses_the_entire_problem_import(
    session: AsyncSession, uberadmin: UberAdmin, domain: str, explanation: str
) -> None:
    """Importing a forbidden explanation creates neither a problem nor its cases."""
    from sqlalchemy import func, select

    from arena.models.arena_problems import ArenaProblem
    from shared.services.problem_package import PackageError
    from web.models.problem import Problem

    author = await _make_author(session)
    contest = await _make_contest(session, created_by_uberadmin_id=uberadmin.id)
    await session.commit()
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(_standard_package())) as source, zipfile.ZipFile(buffer, "w") as target:
        for member in source.namelist():
            target.writestr(member, source.read(member))
        target.writestr("explanation/001.txt", explanation)
    before = {model: await session.scalar(select(func.count()).select_from(model)) for model in (Problem, ArenaProblem)}
    with pytest.raises(PackageError, match="Explanation for test case 1"):
        if domain == "arena":
            await _import_zip(
                session,
                zip_bytes=buffer.getvalue(),
                caller_id=author.id,
                image_service=ImageProcessingService(),
                testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
            )
        else:
            await import_problem_from_zip(
                session,
                contest,
                buffer.getvalue(),
                web_settings.PROBLEM_TESTCASE_DIR,
                web_settings.PROBLEM_STATEMENT_DIR,
                ImageProcessingService(),
            )
    after = {model: await session.scalar(select(func.count()).select_from(model)) for model in before}
    assert after == before


def test_sparse_package_explanation_error_names_original_member(tmp_path: Path) -> None:
    """The third retained case is source case 005, and the error names that exact member."""
    from shared.services.problem_package import PackageError, read_problem_package

    path = tmp_path / "sparse.zip"
    with zipfile.ZipFile(io.BytesIO(_standard_package())) as source, zipfile.ZipFile(path, "w") as target:
        for member in source.namelist():
            target.writestr(member, source.read(member))
        for ordinal in (3, 5):
            target.writestr(f"in/{ordinal:03d}.in", "in")
            target.writestr(f"out/{ordinal:03d}.out", "out")
        target.writestr("explanation/005.txt", "https://invalid.example")
    with pytest.raises(PackageError, match=r"test case 5 \(explanation/005.txt\)"), read_problem_package(path):
        pytest.fail("Invalid package was accepted")
