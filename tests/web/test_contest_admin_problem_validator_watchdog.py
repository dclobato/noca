#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The interactive watchdog note on the Contest validator page, and its budgets."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema import contest_languages as contest_languages_table
from shared.enumerations import ProblemValidatorType
from shared.services.interactive_watchdog import WatchdogBudget
from shared.services.valkey_service.worker_presence import WorkerClass, publish_worker_presence
from tests.web.test_contest_admin_problem_chooser import (  # reuse the editor harness
    _build_app,
    upcoming_contest,  # noqa: F401
)
from web.models.contest import Contest
from web.models.language import Language
from web.models.problem import Problem, ProblemLanguageLimit
from web.models.users import UberAdmin
from web.services.interactive_watchdog_budgets import contest_case_budgets

SLUG = "chooser-contest"


def _language(language_id: str, name: str) -> Language:
    return Language(
        id=language_id,
        name=name,
        icon="code",
        compile_image="noca/test:compile",
        run_image="noca/test:run",
        compile_cmd=["true"],
        run_cmd=["true"],
        source_filename="main.src",
        artifact_path="/sandbox/main.src",
        artifact_is_source=True,
        compile_timeout_s=10.0,
    )


async def _interactive_problem(session: AsyncSession, contest: Contest, *, time_limit_ms: int = 1000) -> Problem:
    problem = Problem(
        title="Guessing Game",
        validator_type=ProblemValidatorType.INTERACTIVE,
        color="#000000",
        time_limit_ms=time_limit_ms,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        contest_id=contest.id,
        ordinal=1,
    )
    session.add(problem)
    await session.flush()
    return problem


async def _enable(session: AsyncSession, contest: Contest, *languages: Language) -> None:
    session.add_all(languages)
    await session.flush()
    for language in languages:
        await session.execute(insert(contest_languages_table).values(contest_id=contest.id, language_id=language.id))


def _override(problem: Problem, language: Language, *, time_limit_ms: int, repetitions: int) -> ProblemLanguageLimit:
    return ProblemLanguageLimit(
        problem_id=problem.id,
        language_id=language.id,
        time_limit_ms=time_limit_ms,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=None,
        repetitions=repetitions,
    )


async def _publish_judge(client: Any, worker_id: str, seconds: int | None) -> None:
    await publish_worker_presence(
        client,
        worker_class=WorkerClass.AUTOJUDGE,
        worker_id=worker_id,
        started_at=datetime(2026, 9, 19, 12, 0, tzinfo=UTC),
        ttl_seconds=60,
        interactive_watchdog_seconds=seconds,
    )


def _http(session: AsyncSession, contest: Contest, actor: UberAdmin, runtime: Any | None) -> AsyncClient:
    app = _build_app(session, contest, actor)
    if runtime is not None:
        app.state.valkey_runtime = runtime
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


def _validator_page(problem_id: str) -> str:
    return f"/c/{SLUG}/admin/problems/{problem_id}/judgment/validator"


# --- budgets ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_languages_without_override_share_the_single_run_fallback(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    await _enable(session, upcoming_contest, _language("c-wd", "C"), _language("py-wd", "Python 3"))
    problem = await _interactive_problem(session, upcoming_contest, time_limit_ms=2500)

    assert await contest_case_budgets(session, upcoming_contest, problem) == [WatchdogBudget("C, Python 3", 2500)]


@pytest.mark.asyncio
async def test_an_override_with_repetitions_gets_its_own_budget(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    """A small base limit does not hide 7,000 ms repeated ten times."""
    c_language, python = _language("c-wd", "C"), _language("py-wd", "Python 3")
    await _enable(session, upcoming_contest, c_language, python)
    problem = await _interactive_problem(session, upcoming_contest, time_limit_ms=1000)
    session.add(_override(problem, python, time_limit_ms=7000, repetitions=10))
    await session.flush()

    assert await contest_case_budgets(session, upcoming_contest, problem) == [
        WatchdogBudget("Python 3", 70_000),
        WatchdogBudget("C", 1000),
    ]


@pytest.mark.asyncio
async def test_an_override_for_a_language_the_contest_does_not_accept_is_ignored(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    enabled, disabled = _language("c-wd", "C"), _language("java-wd", "Java")
    await _enable(session, upcoming_contest, enabled)
    session.add(disabled)
    problem = await _interactive_problem(session, upcoming_contest)
    session.add(_override(problem, disabled, time_limit_ms=90_000, repetitions=5))
    await session.flush()

    assert await contest_case_budgets(session, upcoming_contest, problem) == [WatchdogBudget("C", 1000)]


@pytest.mark.asyncio
async def test_a_contest_without_languages_reports_the_fallback(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
) -> None:
    problem = await _interactive_problem(session, upcoming_contest, time_limit_ms=4000)

    assert await contest_case_budgets(session, upcoming_contest, problem) == [WatchdogBudget("all languages", 4000)]


# --- page ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_page_shows_the_lowest_live_watchdog_and_warns_per_language(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    valkey_client: Any,
) -> None:
    c_language, python = _language("c-wd", "C"), _language("py-wd", "Python 3")
    await _enable(session, upcoming_contest, c_language, python)
    problem = await _interactive_problem(session, upcoming_contest)
    session.add(_override(problem, python, time_limit_ms=7000, repetitions=10))
    await session.commit()
    await _publish_judge(valkey_client, "judge-a", 300)
    await _publish_judge(valkey_client, "judge-b", 60)

    async with _http(session, upcoming_contest, uberadmin, valkey_client) as client:
        response = await client.get(_validator_page(problem.id))

    assert response.status_code == 200
    text = response.text
    assert "The lowest safety watchdog among the currently live judges is" in text
    assert "<strong>60 s</strong> per test-case attempt" in text
    assert "PROBLEM_TIME_LIMIT" in text
    assert "alert-warning" in text
    assert "Python 3: 70000 ms" in text
    assert "C: 1000 ms" not in text


@pytest.mark.asyncio
async def test_the_page_raises_no_warning_below_the_watchdog(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    valkey_client: Any,
) -> None:
    await _enable(session, upcoming_contest, _language("c-wd", "C"))
    problem = await _interactive_problem(session, upcoming_contest, time_limit_ms=59_999)
    await session.commit()
    await _publish_judge(valkey_client, "judge-a", 60)

    async with _http(session, upcoming_contest, uberadmin, valkey_client) as client:
        text = (await client.get(_validator_page(problem.id))).text

    assert "<strong>60 s</strong>" in text
    assert "data-interactive-watchdog" in text
    assert "alert-warning" not in text


@pytest.mark.asyncio
async def test_the_page_reports_unknown_when_no_judge_is_live(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    valkey_client: Any,
) -> None:
    problem = await _interactive_problem(session, upcoming_contest, time_limit_ms=900_000)
    await session.commit()

    async with _http(session, upcoming_contest, uberadmin, valkey_client) as client:
        text = (await client.get(_validator_page(problem.id))).text

    assert "<strong>unknown</strong>: no judge is online." in text
    assert "alert-warning" not in text


@pytest.mark.asyncio
async def test_the_page_reports_unknown_when_a_live_judge_does_not_publish(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
    valkey_client: Any,
) -> None:
    problem = await _interactive_problem(session, upcoming_contest)
    await session.commit()
    await _publish_judge(valkey_client, "judge-new", 600)
    await _publish_judge(valkey_client, "judge-old", None)

    async with _http(session, upcoming_contest, uberadmin, valkey_client) as client:
        text = (await client.get(_validator_page(problem.id))).text

    assert "1 of 2 live judges do not report it." in text
    assert "600 s" not in text


@pytest.mark.asyncio
async def test_the_page_still_renders_when_presence_cannot_be_read(
    session: AsyncSession,
    upcoming_contest: Contest,  # noqa: F811
    uberadmin: UberAdmin,
) -> None:
    """The harness's Valkey stand-in has no presence API, as a broken runtime would."""
    problem = await _interactive_problem(session, upcoming_contest)
    await session.commit()

    async with _http(session, upcoming_contest, uberadmin, None) as client:
        response = await client.get(_validator_page(problem.id))

    assert response.status_code == 200
    assert "status could not be read." in response.text
