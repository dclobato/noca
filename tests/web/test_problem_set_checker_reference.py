#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Released problem sets expose sample outputs and keep checker references private."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import ProblemValidatorType
from shared.services.problem_package.constants import FORMAT_VERSION
from shared.services.testcase_files import save_testcase_reference
from tests.web.test_problem_set_service import _build_app
from web.config import settings
from web.models.contest import Contest
from web.models.problem import Problem, ProblemTestCase
from web.services.problem_service.files import save_md_statement, save_testcase_files
from web.services.problem_set_cache import cached_archive_path


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_a_released_problem_set_keeps_checker_references_private(
    session: AsyncSession, stopped_contest: Contest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    monkeypatch.setattr(settings, "PUBLIC_PROBLEM_PACK_PATH", tmp_path if cached else None)
    if cached:
        path = cached_archive_path(tmp_path, stopped_contest)
        with zipfile.ZipFile(path, "w") as stale:
            stale.writestr("problems/001-A/out/0001.out", b"sample-ref\n")
        path.with_suffix(".zip.sha256").write_text(
            json.dumps({"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "format_version": FORMAT_VERSION}),
            encoding="ascii",
        )
    problem = Problem(
        contest_id=stopped_contest.id,
        title="Checker",
        ordinal=1,
        color="#ff0000",
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    session.add(problem)
    await session.flush()
    save_md_statement(problem.id, "# Checker\n", settings.PROBLEM_STATEMENT_DIR)
    for ordinal, reference in ((1, b"sample-ref\n"), (2, b"secret-ref\n"), (3, None)):
        in_size, out_size = save_testcase_files(
            problem.id,
            ordinal,
            f"{ordinal}\n".encode(),
            b"public example\n" if ordinal == 1 else None,
            settings.PROBLEM_TESTCASE_DIR,
        )
        reference_size = (
            save_testcase_reference(problem.id, ordinal, reference, settings.PROBLEM_TESTCASE_DIR)
            if reference is not None
            else None
        )
        session.add(
            ProblemTestCase(
                problem_id=problem.id,
                ordinal=ordinal,
                is_sample=ordinal == 1,
                input_size_bytes=in_size,
                output_size_bytes=out_size,
                reference_size_bytes=reference_size,
            )
        )
    await session.commit()

    app = _build_app(session)
    url = f"/problem-set/{stopped_contest.login_slug}.zip"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        unreleased = await client.get(url)
        stopped_contest.release_problem_set_after_end = True
        await session.commit()
        released = await client.get(url)

    assert unreleased.status_code == 404
    assert released.status_code == 200
    with zipfile.ZipFile(io.BytesIO(released.content)) as archive:
        names = set(archive.namelist())
        assert archive.read("problems/001-A/out/0001.out") == b"public example\n"
        assert "problems/001-A/out/0002.out" not in names
        assert not any("/reference/" in name for name in names)
        assert b"sample-ref" not in b"".join(archive.read(name) for name in names)
        assert b"secret-ref" not in b"".join(archive.read(name) for name in names)
        manifest = json.loads(archive.read("problems/001-A/problem.json"))
        assert not any(name.startswith("reference/") for name in manifest["sha256"])
    assert "problems/001-A/in/0003.in" in names
    assert "problems/001-A/out/0003.out" not in names
