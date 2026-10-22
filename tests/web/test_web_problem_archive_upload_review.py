#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Upload-route regressions for issue 327 review findings."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.problem_package.constants import MAX_MEMBER_UNCOMPRESSED_BYTES
from tests.shared._testcase_archives import build_large_testcase_zip
from tests.web.test_contest_admin_problem_judgment import (
    _cases,
    _make_problem,
    _on_disk,
    _page,
)
from tests.web.test_contest_admin_problem_judgment import (
    client as client,
)
from tests.web.test_contest_admin_problem_judgment import (
    upcoming_contest as upcoming_contest,
)
from web.models.contest import Contest


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["upload", "bulk", "replace", "retained"])
async def test_oversized_zip_upload_keeps_existing_cases(
    client: AsyncClient,
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    action: str,
) -> None:
    """All Contest upload routes reject oversized expanded files before mutation."""
    problem = await _make_problem(session, upcoming_contest)
    problem_id = problem.id
    case_id = (await _cases(session, problem_id))[0].id
    before = _on_disk(problem_id)
    url = _page(problem_id) + "/" + action
    field = "tc_add_zip" if action == "upload" else "tc_bulk_zip"
    if action in {"replace", "retained"}:
        url = _page(problem_id) + f"/{case_id}/replace"
        field = "zip_file"
        if action == "retained":
            url = url.replace("/judgment/test-cases/", "/test-cases/")
    archive = build_large_testcase_zip(MAX_MEMBER_UNCOMPRESSED_BYTES + 1)
    response = await client.post(url, files={field: ("large.zip", archive, "application/zip")})
    rendered = await client.get(_page(problem_id))
    assert response.status_code == 303
    assert "per-member limit is 67108864" in rendered.text
    assert _on_disk(problem_id) == before
    assert len(await _cases(session, problem_id)) == 2
