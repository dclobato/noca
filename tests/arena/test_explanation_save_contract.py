#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Both domains reject complete actions rather than partially changing cases."""

import io
import zipfile

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.arena.test_admin_problem_judgment import _cases as arena_cases
from tests.arena.test_admin_problem_judgment import _on_disk as arena_files
from tests.browser.test_explanation_editor_ui import _client
from tests.web.test_contest_admin_problem_chooser import upcoming_contest  # noqa: F401
from tests.web.test_contest_admin_problem_judgment import _cases as web_cases
from tests.web.test_contest_admin_problem_judgment import _on_disk as web_files
from web.models.contest import Contest
from web.models.users import UberAdmin


def _zip(members: dict[str, bytes]) -> bytes:
    """Build a single-case or bulk archive with exactly these members."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return buffer.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
@pytest.mark.parametrize("interactive", [False, True])
async def test_disallowed_saves_are_atomic_and_empty_zip_explanations_preserve_existing(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    module: str,
    interactive: bool,  # noqa: F811
) -> None:
    """Direct edits, append uploads, replacement and bulk archives reject before changing files or rows."""
    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module, interactive=interactive)
    cases_for = arena_cases if module == "arena" else web_cases
    files_for = arena_files if module == "arena" else web_files
    try:
        cases = await cases_for(session, problem_id)
        tc = cases[0]
        tc.explanation = "**Original**"
        await session.commit()
        before = files_for(problem_id)
        edit = (
            f"/admin/problems/{problem_id}/testcases/{tc.id}/edit"
            if module == "arena"
            else f"/c/{upcoming_contest.login_slug}/admin/problems/{problem_id}/test-cases/{tc.id}/edit"
        )
        data = (
            {"input_content": "changed", "output_content": "changed"}
            if module == "arena"
            else {"tc_in": "changed", "tc_out": "changed"}
        )
        for bad in [
            "[local](/relative)",
            "![image](https://external.example/x)",
            "<b>raw HTML</b>",
            "www.example.org",
            "me@example.org",
        ]:
            response = await client.post(edit, data=data | {"explanation": bad, "is_sample": "true"})
            assert response.status_code == 422
            assert "disallowed content" in response.text
            response = await client.post(
                path,
                data={
                    "tc_in_0": "valid",
                    "tc_out_0": "valid",
                    "tc_explanation_0": "**valid**",
                    "tc_in_3": "changed",
                    "tc_out_3": "changed",
                    "tc_explanation_3": bad,
                },
            )
            assert response.status_code == 422
            assert "tc_explanation_3" in response.text and 'data-tc-next-index="4"' in response.text
            assert len(await cases_for(session, problem_id)) == 2
            assert (await cases_for(session, problem_id))[0].explanation == "**Original**"
            assert files_for(problem_id) == before
        single = {"input.txt": b"changed", "output.txt": b"changed"}
        valid = _zip(single | {"explanation.txt": b"**valid**"})
        invalid = _zip(single | {"explanation.txt": b"https://external.example"})
        response = await client.post(
            path + "/upload",
            files=[
                ("tc_add_zip", ("valid.zip", valid, "application/zip")),
                ("tc_add_zip", ("invalid.zip", invalid, "application/zip")),
            ],
        )
        assert response.status_code == 303
        assert len(await cases_for(session, problem_id)) == 2
        assert files_for(problem_id) == before
        response = await client.post(
            path + "/bulk",
            files={
                "tc_bulk_zip": (
                    "bulk.zip",
                    _zip(
                        {
                            "in/001.in": b"changed",
                            "out/001.out": b"changed",
                            "explanation/001.txt": b"<https://external.example>",
                        }
                    ),
                    "application/zip",
                )
            },
        )
        assert response.status_code == 303
        assert files_for(problem_id) == before
        for suffix in [path + f"/{tc.id}/replace", edit.removesuffix("/edit") + "/replace"]:
            response = await client.post(suffix, files={"zip_file": ("bad.zip", invalid, "application/zip")})
            assert response.status_code == 303
            assert files_for(problem_id) == before
            assert (await cases_for(session, problem_id))[0].explanation == "**Original**"
        for extra in [{}, {"explanation.txt": b""}, {"explanation.txt": b" \n\t"}]:
            response = await client.post(
                path + f"/{tc.id}/replace", files={"zip_file": ("empty.zip", _zip(single | extra), "application/zip")}
            )
            assert response.status_code == 303
            assert (await cases_for(session, problem_id))[0].explanation == "**Original**"
        # Literal examples and an explicitly empty field remain valid.
        response = await client.post(edit, data=data | {"explanation": "`https://external.example`"})
        assert response.status_code == 303
        assert (await cases_for(session, problem_id))[0].explanation == "`https://external.example`"
        response = await client.post(edit, data=data | {"explanation": "  "})
        assert response.status_code == 303
        assert (await cases_for(session, problem_id))[0].explanation is None
    finally:
        await client.aclose()
