#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Upload-route regressions for issue 327 review findings."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.problem_package.constants import MAX_MEMBER_UNCOMPRESSED_BYTES
from tests.arena.test_admin_problem_judgment import _cases, _client, _make_problem, _on_disk, _page, _zip
from tests.shared._testcase_archives import build_large_testcase_zip


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["upload", "bulk", "replace", "retained"])
async def test_oversized_zip_upload_keeps_existing_cases(session: AsyncSession, action: str) -> None:
    """Every upload entry point rejects expanded members above the shared ceiling."""
    client, judge_id = await _client(session, "arena-zip-size@test.example")
    problem_id = await _make_problem(session, judge_id)
    case_id = (await _cases(session, problem_id))[0].id
    before = _on_disk(problem_id)
    url = _page(problem_id) + "/" + action
    field = "tc_add_zip" if action == "upload" else "tc_bulk_zip"
    if action in {"replace", "retained"}:
        url = _page(problem_id) + f"/{case_id}/replace"
        field = "zip_file"
        if action == "retained":
            url = url.replace("/judgment/test-cases/", "/testcases/")
    archive = build_large_testcase_zip(MAX_MEMBER_UNCOMPRESSED_BYTES + 1)
    async with client:
        response = await client.post(url, files={field: ("large.zip", archive, "application/zip")})
        rendered = await client.get(_page(problem_id))
    assert response.status_code == 303
    assert "per-member limit is 67108864" in rendered.text
    assert _on_disk(problem_id) == before
    assert len(await _cases(session, problem_id)) == 2


@pytest.mark.asyncio
async def test_failed_bulk_mutation_does_not_flash_parser_warnings(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warnings about discarded files are shown only when an import succeeds."""
    client, judge_id = await _client(session, "arena-zip-warning@test.example")
    problem_id = await _make_problem(session, judge_id)
    before = _on_disk(problem_id)

    async def refuse(*args: object, **kwargs: object) -> None:
        raise ValueError("Mutation refused")

    monkeypatch.setattr("arena.routes.admin_problem_judgment.apply_case_action", refuse)
    archive = _zip({"case.in": b"input", "case.out": b"output", "unused.in": b"unused"})
    async with client:
        response = await client.post(
            _page(problem_id) + "/bulk", files={"tc_bulk_zip": ("all.zip", archive, "application/zip")}
        )
        rendered = await client.get(_page(problem_id))
    assert response.status_code == 303
    assert "Mutation refused" in rendered.text
    assert "Files without matching output" not in rendered.text
    assert _on_disk(problem_id) == before
