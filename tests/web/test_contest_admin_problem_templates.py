#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contest problem authoring templates: guidelines modal, starters, and the save refusal."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.enumerations import StatementLanguage
from shared.services.problem_templates import (
    UNEDITED_TEMPLATE_FLASH,
    ProblemTemplateKey,
    ProblemTemplateKind,
    packaged_template,
)
from tests.web.test_contest_admin_problem_chooser import _build_app, _create_form
from web.models.contest import Contest
from web.models.problem import Problem
from web.models.users import UberAdmin


@pytest_asyncio.fixture
async def upcoming_contest(session: AsyncSession, uberadmin: UberAdmin) -> Contest:
    """A contest that has not started yet, so problem creation is allowed."""
    contest = Contest(
        contest_name="Template Contest",
        contest_url="http://templates.example.com",
        login_slug="template-contest",
        start_time=datetime.now(UTC) + timedelta(hours=2),
        duration_minutes=120,
        stop_answers_after=120,
        stop_updating_scoreboard=120,
        clarifications_timeout_minutes=10,
        created_by_uberadmin_id=uberadmin.id,
    )
    session.add(contest)
    await session.flush()
    return contest


@pytest_asyncio.fixture
async def client(session: AsyncSession, upcoming_contest: Contest, uberadmin: UberAdmin) -> AsyncClient:
    """The chooser test's app: chooser, creation and edit routes."""
    app = _build_app(session, upcoming_contest, uberadmin)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False)


def _starter(kind: ProblemTemplateKind, language: StatementLanguage = StatementLanguage.EN) -> str:
    return packaged_template(ProblemTemplateKey(kind, language)).text


def _textarea(markup: str, element_id: str) -> str:
    match = re.search(rf'<textarea id="{element_id}"[^>]*>(.*?)</textarea>', markup, re.DOTALL)
    assert match, element_id
    return html.unescape(match.group(1))


async def _problem_count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(Problem)) or 0)


@pytest.mark.asyncio
async def test_chooser_opens_the_guidelines_modal(client: AsyncClient, upcoming_contest: Contest) -> None:
    """The guidelines open on load, in every language, and can be reopened."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/new")

    markup = response.text
    assert response.status_code == 200
    assert "data-noca-guidelines-autoshow" in markup
    assert 'data-bs-target="#problem-guidelines-modal"' in markup
    assert "problem-guidelines-modal.js" in markup
    for language in StatementLanguage:
        assert f'id="guidelines-src-{language.value}"' in markup


@pytest.mark.asyncio
async def test_creation_editor_opens_with_starters_and_a_template_language_select(
    client: AsyncClient, upcoming_contest: Contest
) -> None:
    """Contest problems store no language, so the editor offers a template-only select."""
    response = await client.get(f"/c/{upcoming_contest.login_slug}/admin/problems/new/standard")

    markup = response.text
    assert response.status_code == 200
    assert _textarea(markup, "stmt-md-editor").strip() == _starter(ProblemTemplateKind.STATEMENT).strip()
    assert _textarea(markup, "editorial-md-editor").strip() == _starter(ProblemTemplateKind.EDITORIAL).strip()
    assert 'id="template_language"' in markup
    assert 'data-template-language-source="template_language"' in markup
    blob = re.search(r'id="problem-template-sources"[^>]*>(.*?)</script>', markup, re.S)
    assert blob
    assert json.loads(blob.group(1))["editorial"]["es"] == _starter(ProblemTemplateKind.EDITORIAL, StatementLanguage.ES)
    assert "problem-template-language.js" in markup


@pytest.mark.asyncio
async def test_create_refuses_unedited_starters_without_writing(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """Both fields are reported, the warning is flashed, and no problem is created."""
    before = await _problem_count(session)
    response = await client.post(
        f"/c/{upcoming_contest.login_slug}/admin/problems/new/standard",
        data=_create_form(
            md_content=_starter(ProblemTemplateKind.STATEMENT, StatementLanguage.PT),
            editorial=_starter(ProblemTemplateKind.EDITORIAL),
        ),
    )

    assert response.status_code == 422
    assert await _problem_count(session) == before
    assert html.escape(UNEDITED_TEMPLATE_FLASH, quote=False) in response.text
    assert 'id="statement-server-error"' in response.text
    assert 'id="editorial-server-error"' in response.text


@pytest.mark.asyncio
async def test_a_pdf_statement_skips_the_markdown_check(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """The Markdown field is not what gets saved when the statement is a PDF."""
    response = await client.post(
        f"/c/{upcoming_contest.login_slug}/admin/problems/new/standard",
        data=_create_form(statement_source="pdf", md_content=_starter(ProblemTemplateKind.STATEMENT)),
    )

    # Refused for the missing PDF only -- never for the leftover Markdown starter.
    assert response.status_code == 422
    assert html.escape(UNEDITED_TEMPLATE_FLASH, quote=False) not in response.text


@pytest.mark.asyncio
async def test_edit_refuses_an_unedited_editorial(
    client: AsyncClient, session: AsyncSession, upcoming_contest: Contest
) -> None:
    """The rule holds on every save, not only on creation."""
    slug = upcoming_contest.login_slug
    created = await client.post(f"/c/{slug}/admin/problems/new/standard", data=_create_form())
    assert created.status_code == 303, created.text
    problem = (await session.scalars(select(Problem).where(Problem.title == "Chosen Problem"))).one()

    response = await client.post(
        f"/c/{slug}/admin/problems/{problem.id}/edit",
        data={
            **_create_form(),
            "statement_source": "unchanged",
            "md_content": "",
            "editorial": _starter(ProblemTemplateKind.EDITORIAL, StatementLanguage.ES),
            "active_tab": "editorial",
        },
    )

    assert response.status_code == 422
    assert 'id="editorial-server-error"' in response.text
    await session.refresh(problem)
    assert problem.editorial is None
