#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest output-checker registration, pages, and test cases (#382)."""

# ruff: noqa: F811 - `upcoming_contest` is a fixture imported from the shared editor harness.

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import problem_custom_validators
from shared.enumerations import CustomValidatorActiveState, CustomValidatorCandidateState, ProblemValidatorType
from shared.services.problem_judgeability import judgeability_error
from shared.services.testcase_files import get_testcase_path, save_testcase_files
from tests.web.test_contest_admin_problem_chooser import (  # reuse the editor harness
    _build_app,
    upcoming_contest,  # noqa: F401
)
from web.config import settings
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem, ProblemCustomValidator, ProblemTestCase
from web.models.users import UberAdmin, User
from web.routes.contest_admin_problem_checker import router as checker_router
from web.routes.contest_admin_problem_tc import router as satellite_tc_router
from web.routes.contest_judging_fix import get_judging_data_context
from web.services.problem_service.queries import load_contest_problem_judgeability_facts

SLUG = "chooser-contest"
_ENQUEUE = "web.routes.contest_admin_problem_checker.enqueue_custom_validator_validation_job"
_LANGUAGE = "python3-checker"


@pytest_asyncio.fixture
async def client(session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin) -> AsyncClient:  # noqa: F811
    app: FastAPI = _build_app(session, upcoming_contest, uberadmin)
    app.include_router(checker_router)
    app.include_router(satellite_tc_router)
    session.add(
        Language(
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
        )
    )
    await session.commit()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


async def _problem(
    session: AsyncSession, contest: Contest, strategy: ProblemValidatorType = ProblemValidatorType.OUTPUT_CHECKER
) -> Problem:
    problem = Problem(
        title="Checker Problem",
        validator_type=strategy,
        color="#000000",
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        contest_id=contest.id,
        ordinal=1,
    )
    session.add(problem)
    await session.commit()
    return problem


async def _add_active(session: AsyncSession, problem: Problem) -> None:
    session.add(
        ProblemCustomValidator(
            problem_id=problem.id,
            validator_type=problem.validator_type,
            active_language_id=_LANGUAGE,
            active_source="print('active')\n",
            active_state=CustomValidatorActiveState.VALID,
            active_validated_at=datetime.now(UTC),
        )
    )
    await session.commit()


async def _row(session: AsyncSession, problem_id: str) -> ProblemCustomValidator | None:
    return await session.scalar(
        select(ProblemCustomValidator)
        .where(ProblemCustomValidator.problem_id == problem_id)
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
    return f"/c/{SLUG}/admin/problems/{problem_id}/checker{suffix}"


# ── Upload ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_upload_stages_source_and_language_then_enqueues(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
        response = await client.post(_url(problem.id), data=_form(), files=_file())

    assert response.status_code == 303
    row = await _row(session, problem.id)
    assert row is not None
    assert row.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    assert row.candidate_state is CustomValidatorCandidateState.PENDING
    assert row.candidate_language_id == _LANGUAGE
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[1].candidate_token == row.candidate_token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("form", "content"),
    [
        (_form(language_id="no-such-language"), b"print(1)\n"),
        (_form(), b""),
        (_form(), b"\xff\xfe"),
    ],
    ids=["inactive-language", "empty-source", "not-utf8"],
)
async def test_an_invalid_upload_writes_nothing(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest, form: dict[str, str], content: bytes
) -> None:
    problem = await _problem(session, upcoming_contest)
    with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
        response = await client.post(_url(problem.id), data=form, files=_file(content))

    assert response.status_code == 303
    assert await _row(session, problem.id) is None
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", [ProblemValidatorType.STANDARD, ProblemValidatorType.INTERACTIVE])
async def test_only_a_checker_problem_takes_a_checker(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest, strategy: ProblemValidatorType
) -> None:
    problem = await _problem(session, upcoming_contest, strategy)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file())

    assert await _row(session, problem.id) is None


@pytest.mark.asyncio
async def test_a_replacement_keeps_the_active_checker_until_it_compiles(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    await _add_active(session, problem)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file(b"print('new')\n"))

    row = await _row(session, problem.id)
    assert row is not None
    assert row.active_source == "print('active')\n"
    assert row.candidate_source == "print('new')\n"


@pytest.mark.asyncio
async def test_an_upload_leaves_sample_cases_alone(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """Unlike an interactive upload, a checker shows ordinary sample cases."""
    problem = await _problem(session, upcoming_contest)
    session.add(ProblemTestCase(problem_id=problem.id, ordinal=1, is_sample=True, input_size_bytes=2))
    await session.commit()
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file())

    case = await session.scalar(
        select(ProblemTestCase)
        .where(ProblemTestCase.problem_id == problem.id)
        .execution_options(populate_existing=True)
    )
    assert case is not None and case.is_sample is True


# ── Remove, download, view, status ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_removal_clears_the_checker_and_keeps_the_strategy(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    await _add_active(session, problem)

    response = await client.post(_url(problem.id, "/remove"))

    assert response.status_code == 303
    assert await _row(session, problem.id) is None
    await session.refresh(problem)
    assert problem.validator_type is ProblemValidatorType.OUTPUT_CHECKER
    facts = await load_contest_problem_judgeability_facts(session, problem.id)
    assert judgeability_error(facts) is not None


@pytest.mark.asyncio
async def test_download_and_view_serve_only_the_current_active_checker(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file(b"print('candidate')\n"))

    # Only a candidate exists: there is no active checker to offer.
    assert (await client.get(_url(problem.id, "/source"))).status_code == 404
    assert (await client.get(_url(problem.id, "/source/view"))).status_code == 404

    # The harness shares one session with the app; drop what the upload cached.
    session.expire(problem, ["custom_validator"])
    await client.post(_url(problem.id, "/remove"))
    await _add_active(session, problem)
    session.expire(problem, ["custom_validator"])
    download = await client.get(_url(problem.id, "/source"))
    view = await client.get(_url(problem.id, "/source/view"))

    assert download.status_code == 200
    assert download.content == b"print('active')\n"
    assert 'filename="checker-active-A.' in download.headers["content-disposition"]
    assert view.status_code == 200
    assert "Current active checker source code" in view.text


@pytest.mark.asyncio
async def test_the_status_fragment_shows_both_revisions(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    await _add_active(session, problem)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file())

    response = await client.get(_url(problem.id, "/status"))

    assert response.status_code == 200
    assert "Active and validated" in response.text
    assert "Validation pending" in response.text
    assert "hx-get" in response.text


@pytest.mark.asyncio
async def test_legacy_validator_routes_never_expose_a_checker(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """The validator download falls back to a candidate; a checker's must not leak through it."""
    problem = await _problem(session, upcoming_contest)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file())
    legacy = f"/c/{SLUG}/admin/problems/{problem.id}/validator"

    assert (await client.get(f"{legacy}/source")).status_code == 404
    assert (await client.get(f"{legacy}/source/view")).status_code == 404
    assert (await client.get(f"{legacy}/status")).status_code == 404
    await client.post(f"{legacy}/remove", data={"keep_interactions": "true"})
    assert await _row(session, problem.id) is not None


def test_every_checker_route_requires_a_contest_admin() -> None:
    routes = [route for route in checker_router.routes if isinstance(route, APIRoute)]

    assert len(routes) == 5
    for route in routes:
        assert get_judging_data_context in {dependency.call for dependency in route.dependant.dependencies}


# ── Judgment pages ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_checker_page_replaces_the_validator_page(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    await _add_active(session, problem)

    response = await client.get(f"/c/{SLUG}/admin/problems/{problem.id}/judgment/validator")

    assert response.status_code == 200
    assert ">Output checker<" in response.text
    assert "Sample interactions" not in response.text
    assert 'name="whitespace_sensitive"' not in response.text
    assert 'name="float_absolute_tolerance"' not in response.text
    assert "Download current active checker" in response.text


@pytest.mark.asyncio
async def test_a_checker_problem_without_a_checker_opens_on_the_checker_page(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)

    response = await client.get(f"/c/{SLUG}/admin/problems/{problem.id}/judgment")

    assert response.status_code == 303
    assert response.headers["location"].endswith("/judgment/validator")


@pytest.mark.asyncio
async def test_checker_inline_rows_offer_sample_output(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    page = f"/c/{SLUG}/admin/problems/{problem.id}/judgment/test-cases"

    rendered = await client.get(page)
    rejected = await client.post(page, data={"tc_in_0": "", "tc_explanation_0": "why"})

    assert 'data-tc-output-policy="optional"' in rendered.text
    assert rejected.status_code == 422
    assert 'name="tc_in_0"' in rejected.text
    assert 'name="tc_out_0"' in rejected.text
    assert 'name="tc_is_sample_0"' in rejected.text


@pytest.mark.asyncio
async def test_an_inline_checker_case_is_saved_without_a_reference(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    page = f"/c/{SLUG}/admin/problems/{problem.id}/judgment/test-cases"

    response = await client.post(page, data={"tc_in_0": "1 2\n", "tc_out_0": "sample", "tc_is_sample_0": "true"})

    assert response.status_code == 303
    case = await session.scalar(
        select(ProblemTestCase)
        .where(ProblemTestCase.problem_id == problem.id)
        .execution_options(populate_existing=True)
    )
    assert case is not None
    assert case.is_sample is True
    assert case.output_size_bytes == len(b"sample")
    assert case.reference_size_bytes is None
    assert get_testcase_path(problem.id, 1, "out", settings.PROBLEM_TESTCASE_DIR).read_bytes() == b"sample"


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [b"ref\n", b"", None], ids=["present", "present-empty", "absent"])
async def test_an_inline_edit_keeps_the_checker_reference_output(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest, reference: bytes | None
) -> None:
    problem = await _problem(session, upcoming_contest)
    in_size, out_size = save_testcase_files(problem.id, 1, b"old\n", None, settings.PROBLEM_TESTCASE_DIR)
    if reference is not None:
        get_testcase_path(problem.id, 1, "ref", settings.PROBLEM_TESTCASE_DIR).write_bytes(reference)
    case = ProblemTestCase(
        problem_id=problem.id, ordinal=1, is_sample=False, input_size_bytes=in_size, output_size_bytes=out_size
    )
    session.add(case)
    await session.commit()
    problem_id, case_id = problem.id, case.id
    # The harness shares one session with the app; reload the problem's cases.
    session.expire(problem, ["test_cases"])

    response = await client.post(
        f"/c/{SLUG}/admin/problems/{problem_id}/test-cases/{case_id}/edit",
        data={"tc_in": "new\n", "tc_out": "", "explanation": "", "is_sample": "on"},
    )

    assert response.status_code == 303
    assert get_testcase_path(problem_id, 1, "in", settings.PROBLEM_TESTCASE_DIR).read_bytes() == b"new\n"
    out_path = get_testcase_path(problem_id, 1, "ref", settings.PROBLEM_TESTCASE_DIR)
    if reference is None:
        assert not out_path.exists()
    else:
        assert out_path.read_bytes() == reference
    await session.refresh(case)
    assert case.reference_size_bytes == (None if reference is None else len(reference))
    assert case.output_size_bytes == 0
    assert case.is_sample is True


# ── Judgeability ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_checker_problem_is_judgeable_only_with_a_case_and_a_valid_checker(
    session: AsyncSession, upcoming_contest: Contest
) -> None:
    problem = await _problem(session, upcoming_contest)
    session.add(ProblemTestCase(problem_id=problem.id, ordinal=1, is_sample=False, input_size_bytes=2))
    await session.commit()
    assert judgeability_error(await load_contest_problem_judgeability_facts(session, problem.id)) is not None

    await _add_active(session, problem)

    assert judgeability_error(await load_contest_problem_judgeability_facts(session, problem.id)) is None


@pytest.mark.asyncio
async def test_a_reupload_racing_a_promotion_stages_a_complete_candidate(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest, engine: Any
) -> None:
    """The route may hold a validator row loaded before the worker promoted the previous candidate.

    Staging onto that stale instance must still write every candidate field: an
    unchanged language or rule would otherwise be skipped by the ORM while the
    promotion has already cleared it, leaving an incomplete candidate.
    """
    problem = await _problem(session, upcoming_contest)
    with patch(_ENQUEUE, new_callable=AsyncMock):
        await client.post(_url(problem.id), data=_form(), files=_file(b"print('first')\n"))
    # As the next request would, hold the problem with its validator row loaded
    # (candidate still pending) -- then the worker commits underneath it.
    session.expire(problem, ["custom_validator"])
    await session.refresh(problem, ["custom_validator"])
    assert problem.custom_validator is not None
    problem_id, first_token = problem.id, problem.custom_validator.candidate_token
    assert first_token is not None

    # The worker promotes the first candidate on its own connection.
    async with engine.begin() as connection:
        await connection.execute(
            update(problem_custom_validators)
            .where(problem_custom_validators.c.candidate_token == first_token)
            .values(
                active_language_id=problem_custom_validators.c.candidate_language_id,
                active_source=problem_custom_validators.c.candidate_source,
                active_state=CustomValidatorActiveState.VALID,
                active_validated_at=datetime.now(UTC),
                candidate_language_id=None,
                candidate_source=None,
                candidate_token=None,
                candidate_state=None,
            )
        )

    # Same language, new source: only the source and token differ from the stale copy.
    with patch(_ENQUEUE, new_callable=AsyncMock):
        response = await client.post(_url(problem_id), data=_form(), files=_file(b"print('second')\n"))

    assert response.status_code == 303
    row = await _row(session, problem_id)
    assert row is not None
    assert row.active_source == "print('first')\n"
    assert row.candidate_source == "print('second')\n"
    assert row.candidate_state is CustomValidatorCandidateState.PENDING
    assert row.candidate_language_id == _LANGUAGE


# ── Real authorization and frozen contests ───────────────────────────────────


async def _seed_language(session: AsyncSession) -> None:
    if await session.get(Language, _LANGUAGE) is None:
        session.add(
            Language(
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
            )
        )
        await session.commit()


def _unauthenticated_app(session: AsyncSession, contest: Contest, uberadmin: UberAdmin) -> FastAPI:
    """Build the checker app with real contest authentication and authorization."""
    app = _build_app(session, contest, uberadmin, override_auth=False)
    app.include_router(checker_router)
    return app


@pytest.mark.asyncio
async def test_a_request_without_a_session_is_sent_to_login_and_writes_nothing(
    session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin
) -> None:
    await _seed_language(session)
    problem = await _problem(session, upcoming_contest)
    app = _unauthenticated_app(session, upcoming_contest, uberadmin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anonymous:
        with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
            upload = await anonymous.post(_url(problem.id), data=_form(), files=_file())
        download = await anonymous.get(_url(problem.id, "/source"))

    assert upload.status_code == 302
    assert download.status_code == 302
    assert await _row(session, problem.id) is None
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_team_member_is_forbidden_and_writes_nothing(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin, team_user: User
) -> None:
    await _seed_language(session)
    problem = await _problem(session, running_contest)
    app = _unauthenticated_app(session, running_contest, uberadmin)

    async def _as_team(*_args: object, **_kwargs: object) -> User:
        return team_user

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with (
            patch("web.dependencies.get_actor_from_token", _as_team),
            patch(_ENQUEUE, new_callable=AsyncMock) as enqueue,
        ):
            base = f"/c/{running_contest.login_slug}/admin/problems/{problem.id}/checker"
            upload = await client.post(base, data=_form(), files=_file())
            remove = await client.post(f"{base}/remove")

    assert upload.status_code == 403
    assert remove.status_code == 403
    assert await _row(session, problem.id) is None
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_running_contest_stages_upload_but_requires_confirmation_for_removal(
    session: AsyncSession, running_contest: Contest, uberadmin: UberAdmin
) -> None:
    """Compiling a candidate leaves the active checker intact until an authorized publish."""
    await _seed_language(session)
    problem = await _problem(session, running_contest)
    await _add_active(session, problem)
    app = _build_app(session, running_contest, uberadmin)
    app.include_router(checker_router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch(_ENQUEUE, new_callable=AsyncMock) as enqueue:
            upload = await client.post(
                f"/c/{running_contest.login_slug}/admin/problems/{problem.id}/checker",
                data=_form(),
                files=_file(b"print('replacement')\n"),
            )
            remove = await client.post(f"/c/{running_contest.login_slug}/admin/problems/{problem.id}/checker/remove")

    assert upload.status_code == 303
    assert remove.status_code == 409
    row = await _row(session, problem.id)
    assert row is not None
    assert row.active_source == "print('active')\n"
    assert row.candidate_source == "print('replacement')\n"
    enqueue.assert_awaited_once()
