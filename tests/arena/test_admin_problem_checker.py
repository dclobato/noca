#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena output-checker registration, pages, test cases, and gates (#382)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings as arena_settings
from arena.models.arena_problems import ArenaProblem, ArenaProblemCustomValidator, ArenaTestCase
from arena.services import admin_problem_service, admin_problem_tc_service
from shared.db_schema import languages as languages_table
from shared.enumerations import (
    ArenaRole,
    CustomValidatorActiveState,
    CustomValidatorCandidateState,
    ProblemValidatorType,
)
from shared.services.problem_judgeability import judgeability_error
from shared.services.testcase_files import get_testcase_path
from tests.arena._admin_problem_app import build_admin_app, create_user, login_token

_ENQUEUE = "arena.routes.admin_problem_checker.enqueue_custom_validator_validation_job"
_LANGUAGE = "python3-arena-checker"


async def _client(session: AsyncSession, email: str) -> tuple[AsyncClient, str]:
    app = build_admin_app(session)
    judge = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    await session.execute(
        insert(languages_table).values(
            id=_LANGUAGE,
            name="Python 3",
            icon="python",
            compile_image="noca/test:compile",
            run_image="noca/test:run",
            compile_cmd=["true"],
            run_cmd=["true"],
            source_filename="main.py",
            artifact_path="/sandbox/main.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
            active=True,
        )
    )
    await session.commit()
    client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, judge)},
        follow_redirects=False,
    )
    return client, judge.id


async def _problem(
    session: AsyncSession,
    owner_id: str,
    *,
    strategy: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER,
    reference: bytes | None = None,
    cases: int = 0,
) -> str:
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=owner_id,
        title="Checker Problem",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="stmt",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=strategy,
    )
    writers = []
    for ordinal in range(1, cases + 1):
        _case, write_files = await admin_problem_tc_service.create_testcase(
            session,
            problem,
            input_content=f"in-{ordinal}",
            output_content="",
            is_sample=False,
            testcase_dir=arena_settings.PROBLEM_TESTCASE_DIR,
        )
        writers.append(write_files)
    await session.commit()
    for write_files in writers:
        write_files()
    if cases and reference is None:
        get_testcase_path(problem.id, 1, "out", arena_settings.PROBLEM_TESTCASE_DIR).unlink(missing_ok=True)
        await session.execute(
            ArenaTestCase.__table__.update()
            .where(ArenaTestCase.problem_id == problem.id)
            .values(output_size_bytes=None)
        )
    elif cases and reference is not None:
        get_testcase_path(problem.id, 1, "ref", arena_settings.PROBLEM_TESTCASE_DIR).write_bytes(reference)
        await session.execute(
            ArenaTestCase.__table__.update()
            .where(ArenaTestCase.problem_id == problem.id, ArenaTestCase.ordinal == 1)
            .values(reference_size_bytes=len(reference))
        )
    await session.commit()
    return problem.id


async def _add_active(session: AsyncSession, problem_id: str) -> None:
    session.add(
        ArenaProblemCustomValidator(
            problem_id=problem_id,
            validator_type=ProblemValidatorType.OUTPUT_CHECKER,
            active_language_id=_LANGUAGE,
            active_source="print('active')\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    await session.commit()


async def _row(session: AsyncSession, problem_id: str) -> ArenaProblemCustomValidator | None:
    return await session.scalar(
        select(ArenaProblemCustomValidator)
        .where(ArenaProblemCustomValidator.problem_id == problem_id)
        .execution_options(populate_existing=True)
    )


def _form(**overrides: str) -> dict[str, str]:
    form = {
        "language_id": _LANGUAGE,
    }
    form.update(overrides)
    return form


def _file(content: bytes = b"print('checker')\n") -> dict[str, Any]:
    return {"source_file": ("checker.py", content, "text/x-python")}


def _url(problem_id: str, suffix: str = "") -> str:
    return f"/admin/problems/{problem_id}/checker{suffix}"


@pytest.mark.asyncio
async def test_an_upload_stages_source_and_language_then_enqueues(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-upload@test.example")
    problem_id = await _problem(session, judge_id)

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
            response = await client.post(_url(problem_id), data=_form(), files=_file())

    assert response.status_code == 303
    row = await _row(session, problem_id)
    assert row is not None
    assert row.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert row.candidate_state is CustomValidatorCandidateState.PENDING
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("form", "content"),
    [
        (_form(language_id="no-such-language"), b"print(1)\n"),
        (_form(), b"   \n"),
    ],
    ids=["inactive-language", "blank-source"],
)
async def test_an_invalid_upload_writes_nothing(session: AsyncSession, form: dict[str, str], content: bytes) -> None:
    client, judge_id = await _client(session, "arena-checker-invalid@test.example")
    problem_id = await _problem(session, judge_id)

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
            await client.post(_url(problem_id), data=form, files=_file(content))

    assert await _row(session, problem_id) is None
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_a_checker_problem_takes_a_checker(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-strategy@test.example")
    problem_id = await _problem(session, judge_id, strategy=ProblemValidatorType.INTERACTIVE)

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock):
            await client.post(_url(problem_id), data=_form(), files=_file())

    assert await _row(session, problem_id) is None


@pytest.mark.asyncio
async def test_another_editors_problem_is_hidden(session: AsyncSession) -> None:
    owner = await create_user(session, email="arena-checker-owner@test.example", role=ArenaRole.ARENA_JUDGE)
    owner.can_edit = True
    await session.commit()
    problem_id = await _problem(session, owner.id)
    client, _intruder = await _client(session, "arena-checker-intruder@test.example")

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock):
            response = await client.post(_url(problem_id), data=_form(), files=_file())
        download = await client.get(_url(problem_id, "/source"))

    # The ownership gate hides another editor's problem rather than confirming it exists.
    assert response.status_code == 404
    assert download.status_code == 404
    assert await _row(session, problem_id) is None


@pytest.mark.asyncio
async def test_a_replacement_keeps_the_active_checker(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-replace@test.example")
    problem_id = await _problem(session, judge_id)
    await _add_active(session, problem_id)

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock):
            await client.post(_url(problem_id), data=_form(), files=_file(b"print('new')\n"))

    row = await _row(session, problem_id)
    assert row is not None
    assert row.active_source == "print('active')\n"
    assert row.candidate_source == "print('new')\n"


@pytest.mark.asyncio
async def test_removal_keeps_the_strategy_and_disables_an_enabled_problem(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-remove@test.example")
    problem_id = await _problem(session, judge_id, cases=1)
    await _add_active(session, problem_id)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None
    problem.enabled = True
    await session.commit()

    async with client:
        response = await client.post(_url(problem_id, "/remove"))

    assert response.status_code == 303
    assert await _row(session, problem_id) is None
    await session.refresh(problem)
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert problem.enabled is False


@pytest.mark.asyncio
async def test_only_the_current_active_checker_is_downloadable(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-download@test.example")
    problem_id = await _problem(session, judge_id)

    async with client:
        with patch(_ENQUEUE, new_callable=AsyncMock):
            await client.post(_url(problem_id), data=_form(), files=_file(b"print('candidate')\n"))
        candidate_only = await client.get(_url(problem_id, "/source"))
        legacy = await client.get(f"/admin/problems/{problem_id}/validator/source")
        legacy_view = await client.get(f"/admin/problems/{problem_id}/validator/source/view")
        legacy_status = await client.get(f"/admin/problems/{problem_id}/validator/status")
        status = await client.get(_url(problem_id, "/status"))

    assert candidate_only.status_code == 404
    assert legacy.status_code == 404
    assert legacy_view.status_code == 404
    assert legacy_status.status_code == 404
    assert status.status_code == 200
    assert "Validation pending" in status.text

    client, _judge = await _client_for(session, judge_id)
    row = await _row(session, problem_id)
    assert row is not None
    await session.delete(row)
    await session.commit()
    await _add_active(session, problem_id)
    async with client:
        download = await client.get(_url(problem_id, "/source"))
        view = await client.get(_url(problem_id, "/source/view"))

    assert download.status_code == 200
    assert download.content == b"print('active')\n"
    assert 'filename="checker-active-' in download.headers["content-disposition"]
    assert "Current active checker source code" in view.text


async def _client_for(session: AsyncSession, user_id: str) -> tuple[AsyncClient, str]:
    """Another client for an existing user."""
    from arena.models.arena_users import ArenaUser

    app = build_admin_app(session)
    user = await session.get(ArenaUser, user_id)
    assert user is not None
    client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": login_token(app, user)},
        follow_redirects=False,
    )
    return client, user_id


@pytest.mark.asyncio
async def test_the_checker_page_and_checker_test_cases(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-page@test.example")
    problem_id = await _problem(session, judge_id)

    async with client:
        landing = await client.get(f"/admin/problems/{problem_id}/judgment")
        page = await client.get(f"/admin/problems/{problem_id}/judgment/validator")
        cases = await client.get(f"/admin/problems/{problem_id}/judgment/test-cases")

    assert landing.status_code == 303
    assert landing.headers["location"].split("?")[0].endswith("/judgment/validator")
    assert page.status_code == 200
    assert ">Output checker<" in page.text
    assert "Sample interactions" not in page.text
    assert 'name="case_sensitive"' not in page.text
    assert 'data-tc-output-policy="optional"' in cases.text


@pytest.mark.asyncio
async def test_an_inline_checker_case_is_saved_without_a_reference(session: AsyncSession) -> None:
    client, judge_id = await _client(session, "arena-checker-inline@test.example")
    problem_id = await _problem(session, judge_id)

    async with client:
        response = await client.post(
            f"/admin/problems/{problem_id}/judgment/test-cases",
            data={"tc_in_0": "1 2\n", "tc_out_0": "sample", "tc_is_sample_0": "true"},
        )

    assert response.status_code == 303
    case = await session.scalar(
        select(ArenaTestCase).where(ArenaTestCase.problem_id == problem_id).execution_options(populate_existing=True)
    )
    assert case is not None
    assert case.is_sample is True
    assert case.output_size_bytes == len(b"sample")
    assert case.reference_size_bytes is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [b"ref\n", b"", None], ids=["present", "present-empty", "absent"])
async def test_an_inline_edit_keeps_the_checker_reference_output(
    session: AsyncSession, reference: bytes | None
) -> None:
    client, judge_id = await _client(session, f"arena-checker-edit-{reference!r}@test.example".replace("'", ""))
    problem_id = await _problem(session, judge_id, cases=1, reference=reference)
    case = await session.scalar(select(ArenaTestCase).where(ArenaTestCase.problem_id == problem_id))
    assert case is not None

    async with client:
        response = await client.post(
            f"/admin/problems/{problem_id}/testcases/{case.id}/edit",
            data={"input_content": "new\n", "output_content": "", "explanation": "", "is_sample": "true"},
        )

    assert response.status_code == 303
    directory = arena_settings.PROBLEM_TESTCASE_DIR
    assert get_testcase_path(problem_id, 1, "in", directory).read_bytes() == b"new\n"
    out_path = get_testcase_path(problem_id, 1, "ref", directory)
    assert get_testcase_path(problem_id, 1, "out", directory).read_bytes() == b""
    if reference is None:
        assert not out_path.exists()
    else:
        assert out_path.read_bytes() == reference


@pytest.mark.asyncio
async def test_a_checker_problem_needs_a_valid_checker_to_be_judgeable(session: AsyncSession) -> None:
    from arena.services.admin_problem_tc_service import judgeability_facts_for

    _client_unused, judge_id = await _client(session, "arena-checker-gate@test.example")
    problem_id = await _problem(session, judge_id, cases=1)
    problem = await session.get(ArenaProblem, problem_id)
    assert problem is not None

    assert judgeability_error(await judgeability_facts_for(session, problem)) is not None
    await _add_active(session, problem_id)
    assert judgeability_error(await judgeability_facts_for(session, problem)) is None


@pytest.mark.asyncio
async def test_a_reupload_racing_a_promotion_stages_a_complete_candidate(session: AsyncSession, engine: Any) -> None:
    """Staging re-reads the validator row under lock instead of trusting a copy loaded before promotion."""
    from arena.services.admin_problem_checker_service import CheckerUpload, stage_checker_candidate_revision
    from shared.db_schema.arena import arena_problem_custom_validators as table

    _client_unused, judge_id = await _client(session, "arena-checker-race@test.example")
    problem_id = await _problem(session, judge_id)
    problem = await admin_problem_service.get_problem(session, problem_id, caller_id=judge_id, is_admin=True)
    assert problem is not None
    await stage_checker_candidate_revision(session, problem, CheckerUpload(_LANGUAGE, "print('first')\n"))
    await session.commit()
    stale = await _row(session, problem_id)
    assert stale is not None and stale.candidate_token is not None

    async with engine.begin() as connection:
        await connection.execute(
            update(table)
            .where(table.c.candidate_token == stale.candidate_token)
            .values(
                active_language_id=table.c.candidate_language_id,
                active_source=table.c.candidate_source,
                active_state=CustomValidatorActiveState.VALID,
                active_validated_at=datetime.now(UTC),
                candidate_language_id=None,
                candidate_source=None,
                candidate_token=None,
                candidate_state=None,
            )
        )

    await stage_checker_candidate_revision(session, problem, CheckerUpload(_LANGUAGE, "print('second')\n"))
    await session.commit()

    row = await _row(session, problem_id)
    assert row is not None
    assert row.active_source == "print('first')\n"
    assert row.candidate_source == "print('second')\n"
    assert row.candidate_language_id == _LANGUAGE
