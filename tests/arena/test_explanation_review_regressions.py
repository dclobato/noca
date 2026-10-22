#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Confirmed review failures: rollback expiry and rejected-form disk reads."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from arena.routes import admin_problem_judgment, admin_problem_tc
from arena.services.admin_problem_case_actions import ProblemVanished
from tests.arena.test_admin_problem_judgment import _cases
from tests.browser.test_explanation_editor_ui import _client
from tests.web.test_contest_admin_problem_chooser import upcoming_contest  # noqa: F401
from web.models.contest import Contest
from web.models.users import UberAdmin
from web.routes import contest_admin_problem_tc_pages


@pytest.mark.asyncio
@pytest.mark.parametrize("vanished", [False, True])
@pytest.mark.parametrize("target", ["single", "pending"])
async def test_arena_failed_action_handles_real_rollback_without_lazy_reads(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    vanished: bool,
    target: str,
) -> None:
    """Real rollback expires loaded entities; a refusal must still render or redirect safely."""
    client, _path, problem_id = await _client(session, upcoming_contest, uberadmin, "arena")
    tc_id = (await _cases(session, problem_id))[0].id

    async def refuse(*args: object, **kwargs: object) -> None:
        await session.rollback()
        if vanished:
            raise ProblemVanished(problem_id)
        raise ValueError("Staged action refused")

    def no_disk(*args: object, **kwargs: object) -> None:
        pytest.fail("Rejected edits must not read stored test-case content")

    monkeypatch.setattr(admin_problem_tc, "apply_case_action", refuse)
    monkeypatch.setattr(admin_problem_judgment, "apply_case_action", refuse)
    monkeypatch.setattr(admin_problem_tc, "read_testcase_full", no_disk)
    try:
        if target == "single":
            response = await client.post(
                f"/admin/problems/{problem_id}/testcases/{tc_id}/edit",
                data={
                    "input_content": " submitted input ",
                    "output_content": " submitted output ",
                    "explanation": "**submitted explanation**",
                    "is_sample": "true",
                },
            )
        else:
            response = await client.post(
                f"/admin/problems/{problem_id}/judgment/test-cases",
                data={
                    "tc_in_3": " submitted input ",
                    "tc_out_3": " submitted output ",
                    "tc_explanation_3": "**submitted explanation**",
                    "tc_is_sample_3": "true",
                },
            )
        if vanished:
            assert response.status_code == 303
            assert response.headers["location"].endswith("/admin/problems")
        else:
            assert response.status_code == 422
            assert "Staged action refused" in response.text
            assert " submitted input " in response.text
            assert "**submitted explanation**" in response.text
            assert 'data-noca-unsaved="true"' in response.text
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["web", "arena"])
async def test_rejected_edit_does_not_read_stored_files(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    module: str,
) -> None:
    """Policy errors echo submitted source without loading the superseded stored content."""
    from tests.web.test_contest_admin_problem_judgment import _cases as web_cases

    client, path, problem_id = await _client(session, upcoming_contest, uberadmin, module)
    case = (await (_cases if module == "arena" else web_cases)(session, problem_id))[0]

    def no_disk(*args: object, **kwargs: object) -> None:
        pytest.fail("Rejected edits must not read stored test-case content")

    if module == "arena":
        monkeypatch.setattr(admin_problem_tc, "read_testcase_full", no_disk)
        path = f"/admin/problems/{problem_id}/testcases/{case.id}/edit"
        data = {"input_content": "in", "output_content": "out"}
    else:
        monkeypatch.setattr(contest_admin_problem_tc_pages, "_read_testcase_full_for", no_disk)
        path = path.split("/judgment")[0] + f"/test-cases/{case.id}/edit"
        data = {"tc_in": "in", "tc_out": "out"}
    try:
        response = await client.post(path, data=data | {"explanation": "https://invalid.example"})
        assert response.status_code == 422
        assert 'data-noca-unsaved="true"' in response.text
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update", "replace"])
async def test_retained_service_apis_validate_before_mutating_cases(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,  # noqa: F811
    operation: str,
) -> None:
    """The callable service APIs enforce the policy even outside the current route graph."""
    from arena.config import settings
    from arena.models.arena_problems import ArenaProblem
    from arena.services import admin_problem_tc_service

    client, _path, problem_id = await _client(session, upcoming_contest, uberadmin, "arena")
    try:
        problem = await session.get(ArenaProblem, problem_id)
        assert problem is not None
        case = (await _cases(session, problem_id))[0]
        before = (case.explanation, case.input_size_bytes, case.output_size_bytes, case.is_sample)
        with pytest.raises(ValueError, match="disallowed content"):
            if operation == "create":
                await admin_problem_tc_service.create_testcase(
                    session,
                    problem,
                    input_content="changed",
                    output_content="changed",
                    is_sample=False,
                    explanation="https://invalid.example",
                    testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                )
            elif operation == "update":
                await admin_problem_tc_service.update_testcase(
                    session,
                    case,
                    input_content="changed",
                    output_content="changed",
                    is_sample=False,
                    explanation="https://invalid.example",
                    testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                )
            else:
                await admin_problem_tc_service.replace_single_testcase(
                    session,
                    case,
                    input_bytes=b"changed",
                    output_bytes=b"changed",
                    explanation="https://invalid.example",
                    testcase_dir=settings.PROBLEM_TESTCASE_DIR,
                )
        assert (case.explanation, case.input_size_bytes, case.output_size_bytes, case.is_sample) == before
        assert len(await _cases(session, problem_id)) == 2
    finally:
        await client.aclose()
