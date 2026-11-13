#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena problem authoring templates: guidelines modal, starters, and the save refusal."""

from __future__ import annotations

import html
import json
import re

import pytest
from _admin_problem_app import build_admin_app, create_user, login_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.models.arena_problems import ArenaProblem
from arena.services import admin_problem_service
from shared.enumerations import ArenaRole, ProblemValidatorType, StatementLanguage
from shared.services.problem_templates import (
    UNEDITED_TEMPLATE_FLASH,
    ProblemTemplateKey,
    ProblemTemplateKind,
    packaged_template,
)


def _starter(kind: ProblemTemplateKind, language: StatementLanguage = StatementLanguage.EN) -> str:
    return packaged_template(ProblemTemplateKey(kind, language)).text


def _create_form(**overrides: str) -> dict[str, str]:
    payload = {
        "title": "Templated Problem",
        "author_is_owner": "true",
        "time_limit_ms": "1000",
        "memory_limit_kb": "262144",
        "pids_limit": "64",
        "output_limit_in_bytes": "65536",
        "problem_statement": "A statement the author wrote.",
        "editorial": "",
        "statement_language": "en",
        "language_confirmed": "en:en",
    }
    payload.update(overrides)
    return payload


async def _editor_client(session: AsyncSession, email: str) -> tuple[AsyncClient, object]:
    app = build_admin_app(session)
    judge = await create_user(session, email=email, role=ArenaRole.ARENA_JUDGE, can_edit=True)
    client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
        cookies={"arena_access_token": login_token(app, judge)},
    )
    return client, judge


def _textarea(markup: str, element_id: str) -> str:
    match = re.search(rf'<textarea id="{element_id}"[^>]*>(.*?)</textarea>', markup, re.DOTALL)
    assert match, element_id
    return html.unescape(match.group(1))


# ── Guidelines modal ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chooser_opens_the_guidelines_in_every_language(session: AsyncSession) -> None:
    """The modal opens on load, English first, with Portuguese and Spanish one click away."""
    client, _ = await _editor_client(session, "tpl-chooser@test.example")
    async with client:
        response = await client.get("/admin/problems/new")

    markup = response.text
    assert response.status_code == 200
    assert 'id="problem-guidelines-modal"' in markup
    assert "data-noca-guidelines-autoshow" in markup
    assert 'data-bs-target="#problem-guidelines-modal"' in markup
    assert "problem-guidelines-modal.js" in markup
    for language in StatementLanguage:
        assert f'id="guidelines-src-{language.value}"' in markup
    assert re.search(r'id="guidelines-language-en"[^>]*checked', markup)
    assert not re.search(r'id="guidelines-language-pt"[^>]*checked', markup)
    assert html.escape(_starter(ProblemTemplateKind.GUIDELINES, StatementLanguage.PT).splitlines()[0]) in markup


# ── Starters in the creation editor ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_creation_editor_opens_with_the_english_starters(session: AsyncSession) -> None:
    """Both editors start from the default starters, and every language is embedded."""
    client, _ = await _editor_client(session, "tpl-new@test.example")
    async with client:
        response = await client.get("/admin/problems/new/standard")

    markup = response.text
    assert response.status_code == 200
    assert _textarea(markup, "stmt-md-editor").strip() == _starter(ProblemTemplateKind.STATEMENT).strip()
    assert _textarea(markup, "editorial-md-editor").strip() == _starter(ProblemTemplateKind.EDITORIAL).strip()
    blob = re.search(
        r'<script type="application/json"\s+id="problem-template-sources"[^>]*>(.*?)</script>', markup, re.S
    )
    assert blob
    assert 'data-template-language-source="statement_language"' in markup
    data = json.loads(blob.group(1))
    assert data["statement"]["pt"] == _starter(ProblemTemplateKind.STATEMENT, StatementLanguage.PT)
    assert set(data["editorial"]) == {"en", "pt", "es"}
    assert "problem-template-language.js" in markup
    # Arena chooses the language through the statement-language select.
    assert 'id="template_language"' not in markup


@pytest.mark.asyncio
async def test_the_edit_page_carries_no_starters(session: AsyncSession) -> None:
    """An existing problem is never refilled, nor offered a swap."""
    client, judge = await _editor_client(session, "tpl-edit-page@test.example")
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=judge.id,  # type: ignore[attr-defined]
        title="Existing",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="Stored statement.",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.STANDARD,
    )
    await session.commit()
    async with client:
        response = await client.get(f"/admin/problems/{problem.id}/edit")

    markup = response.text
    assert response.status_code == 200
    assert _textarea(markup, "stmt-md-editor").strip() == "Stored statement."
    assert "problem-template-sources" not in markup
    assert "problem-template-language.js" not in markup


# ── Refusing unedited starters ───────────────────────────────────────────────


async def _problem_count(session: AsyncSession) -> int:
    return len((await session.execute(select(ArenaProblem.id))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("language", list(StatementLanguage))
async def test_create_refuses_an_unedited_statement(session: AsyncSession, language: StatementLanguage) -> None:
    """Nothing is written; the form comes back with the author's input and a warning."""
    client, _ = await _editor_client(session, f"tpl-stmt-{language.value}@test.example")
    before = await _problem_count(session)
    statement = _starter(ProblemTemplateKind.STATEMENT, language).replace("\n", "\r\n")
    async with client:
        response = await client.post("/admin/problems/new/standard", data=_create_form(problem_statement=statement))

    assert response.status_code == 422
    assert await _problem_count(session) == before
    assert html.escape(UNEDITED_TEMPLATE_FLASH, quote=False) in response.text
    assert 'id="statement-server-error"' in response.text
    assert 'value="Templated Problem"' in response.text


@pytest.mark.asyncio
async def test_create_refuses_an_unedited_editorial(session: AsyncSession) -> None:
    """An editorial nobody wrote must be written or cleared."""
    client, _ = await _editor_client(session, "tpl-editorial@test.example")
    before = await _problem_count(session)
    async with client:
        response = await client.post(
            "/admin/problems/new/standard",
            data=_create_form(editorial=_starter(ProblemTemplateKind.EDITORIAL, StatementLanguage.ES)),
        )

    assert response.status_code == 422
    assert await _problem_count(session) == before
    assert 'id="editorial-server-error"' in response.text
    assert 'id="statement-server-error"' not in response.text


@pytest.mark.asyncio
async def test_create_succeeds_once_both_fields_are_written(session: AsyncSession) -> None:
    """An edited statement and an empty editorial save normally."""
    client, _ = await _editor_client(session, "tpl-ok@test.example")
    before = await _problem_count(session)
    edited = _starter(ProblemTemplateKind.STATEMENT) + "\nGiven $N$, print $N$."
    async with client:
        response = await client.post("/admin/problems/new/standard", data=_create_form(problem_statement=edited))

    assert response.status_code == 303
    assert await _problem_count(session) == before + 1


@pytest.mark.asyncio
async def test_edit_refuses_an_unedited_starter(session: AsyncSession) -> None:
    """The rule holds on every save, not only on creation."""
    client, judge = await _editor_client(session, "tpl-edit@test.example")
    problem = await admin_problem_service.create_problem(
        session,
        caller_id=judge.id,  # type: ignore[attr-defined]
        title="Saved",
        source=None,
        hide_author_show_source=False,
        time_limit_ms=1000,
        memory_limit_kb=262144,
        pids_limit=64,
        output_limit_in_bytes=65536,
        problem_statement="Stored statement.",
        image_b64=None,
        image_mime=None,
        image_caption=None,
        notes=None,
        category_ids=[],
        validator_type=ProblemValidatorType.STANDARD,
    )
    await session.commit()
    async with client:
        response = await client.post(
            f"/admin/problems/{problem.id}/edit",
            data=_create_form(
                title="Saved",
                editorial=_starter(ProblemTemplateKind.EDITORIAL, StatementLanguage.PT),
                save_action="keep_editing",
            ),
        )

    assert response.status_code == 422
    await session.refresh(problem)
    assert problem.editorial in (None, "")
