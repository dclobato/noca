#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Disposable checks must precede account writes, guardian changes, and mail."""

from __future__ import annotations

import time
from typing import Any, cast

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_user_google_identity import ArenaUserGoogleIdentity
from arena.models.arena_users import ArenaUser
from arena.services import disposable_email_service as policy
from arena.services.google_oauth_service import GoogleIdentityClaims
from arena.services.google_signup_service import create_google_first_account
from arena.services.user_service import UserOperationStatus
from shared.db_schema import security_events
from shared.services.valkey_service import ValkeyRuntime
from tests.arena.test_arena_auth_routes import _build_arena_app, _user_by_email
from tests.arena.test_arena_google_age_gate import _birth_date_for_age
from tests.arena.test_arena_google_login import GOOGLE_EMAIL, build_google_app, create_arena_user, ensure_affiliation
from tests.arena.test_disposable_email_service import MemoryValkey
from tests.arena.test_signup_username import _signup_form


def block_domains(app: FastAPI, *domains: str) -> None:
    """Serve a known, fresh published list without contacting Valkey or the network."""
    store = MemoryValkey()
    store.sets[policy.DOMAINS_KEY] = frozenset(domains)
    store.values[policy.FETCHED_AT_KEY] = repr(time.time())
    app.state.disposable_email_service = policy.DisposableEmailService(cast(ValkeyRuntime, store))


@pytest.mark.parametrize("field", ["email", "email_responsavel_legal"])
@pytest.mark.asyncio
async def test_password_signup_refuses_disposable_before_creation(session: AsyncSession, field: str) -> None:
    """Neither user nor guardian refusals may leave an account or queued mail."""
    app = _build_arena_app(session)
    block_domains(app, "mailinator.com")
    form = _signup_form(name="New Pupil", email="pupil@test.example")
    form["date_of_birth"] = _birth_date_for_age(15)
    form["email_responsavel_legal"] = "guardian@test.example"
    form[field] = "person@sub.mailinator.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/auth/signup", data=form)
    assert response.status_code == 422
    assert "disposable" in response.text.lower()
    assert (await session.execute(select(func.count()).select_from(ArenaUser))).scalar_one() == 0
    assert cast(Any, app.state.email_service.provider).get_sent_emails() == []


@pytest.mark.asyncio
async def test_domain_refusal_does_not_depend_on_account_existence(session: AsyncSession) -> None:
    """An existing account and an unused email on the same domain get the same refusal."""
    app = _build_arena_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        form = _signup_form(name="Existing", email="existing@mailinator.com")
        assert (await client.post("/auth/signup", data=form)).status_code == 303
        block_domains(app, "mailinator.com")
        before = len(cast(Any, app.state.email_service.provider).get_sent_emails())
        for email in ("existing@mailinator.com", "unused@mailinator.com"):
            form["email"] = email
            response = await client.post("/auth/signup", data=form)
            assert response.status_code == 422
            assert "Disposable email addresses are not allowed" in response.text
    assert (await session.execute(select(func.count()).select_from(ArenaUser))).scalar_one() == 1
    assert len(cast(Any, app.state.email_service.provider).get_sent_emails()) == before


@pytest.mark.asyncio
async def test_password_signup_without_list_remains_available(session: AsyncSession) -> None:
    """An unavailable list is deliberately permissive."""
    app = _build_arena_app(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/auth/signup", data=_signup_form(name="Allowed", email="allowed@test.example"))
    assert response.status_code == 303
    assert await _user_by_email(session, "allowed@test.example") is not None


@pytest.mark.asyncio
async def test_google_signup_refuses_disposable_before_account_and_identity(session: AsyncSession) -> None:
    """A verified Google claim must still pass policy before creating rows."""
    app = build_google_app(session)
    block_domains(app, "mailinator.com")
    app.state.google_oauth.set_claims(email="person@mailinator.com")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/auth/google/callback")
        assert response.status_code == 303
        assert response.headers["location"].endswith("/auth/login")
        login = await client.get("/auth/login")
        assert "Disposable email addresses are not allowed" in login.text
    assert (await session.execute(select(func.count()).select_from(ArenaUser))).scalar_one() == 0
    assert (await session.execute(select(func.count()).select_from(ArenaUserGoogleIdentity))).scalar_one() == 0
    app.state.email_service.send_email.assert_not_called()


@pytest.mark.parametrize("email", ["existing@mailinator.com", "existing+google@mailinator.com"])
@pytest.mark.asyncio
async def test_google_service_reports_existing_disposable_account(session: AsyncSession, email: str) -> None:
    """A verified canonical collision takes precedence over the disposable list."""
    app = build_google_app(session)
    block_domains(app, "mailinator.com")
    await create_arena_user(session, email="existing@mailinator.com")
    result = await create_google_first_account(
        session,
        claims=GoogleIdentityClaims(sub="new-google-sub", email=email, email_verified=True, name="Existing"),
        jwt_service=app.state.jwt_service,
        email_service=app.state.email_service,
        url_base="http://testserver",
        disposable_email_service=app.state.disposable_email_service,
    )
    assert result.status == UserOperationStatus.USER_ALREADY_REGISTERED
    assert result.user is None
    assert (await session.execute(select(func.count()).select_from(ArenaUser))).scalar_one() == 1
    assert (await session.execute(select(func.count()).select_from(ArenaUserGoogleIdentity))).scalar_one() == 0
    app.state.email_service.send_email.assert_not_called()


@pytest.mark.asyncio
async def test_google_callback_offers_linking_for_existing_disposable_account(session: AsyncSession) -> None:
    """The callback must use its existing conflict event and linking instructions."""
    app = build_google_app(session)
    block_domains(app, "mailinator.com")
    app.state.google_oauth.set_claims(email="existing@mailinator.com")
    await create_arena_user(session, email="existing@mailinator.com")
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/auth/google/callback")
        assert response.status_code == 303
        assert response.headers["location"].endswith("/auth/login")
        login = await client.get("/auth/login")
    assert "then link your Google account from your profile" in login.text
    assert "Disposable email addresses are not allowed" not in login.text
    events = (await session.execute(select(security_events.c.event_type))).scalars().all()
    assert "google_link_conflict" in events
    assert (await session.execute(select(func.count()).select_from(ArenaUser))).scalar_one() == 1
    assert (await session.execute(select(func.count()).select_from(ArenaUserGoogleIdentity))).scalar_one() == 0
    app.state.email_service.send_email.assert_not_called()


@pytest.mark.parametrize("guardian_email", ["parent@mailinator.com", "not-an-email"])
@pytest.mark.asyncio
async def test_google_completion_refuses_guardian_before_dob_and_terms(
    session: AsyncSession, guardian_email: str
) -> None:
    """A refused guardian must leave the preexisting Google shell unchanged."""
    app = build_google_app(session)
    block_domains(app, "mailinator.com")
    app.state.google_oauth.set_claims()
    await ensure_affiliation(session)
    await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.get("/auth/google/callback")).status_code == 303
        response = await client.post(
            "/auth/google/complete",
            data={"date_of_birth": _birth_date_for_age(15), "email_responsavel_legal": guardian_email, "terms": "on"},
        )
    assert response.status_code == (422 if "@" in guardian_email else 200)
    user = await _user_by_email(session, GOOGLE_EMAIL)
    assert user is not None
    await session.refresh(user)
    assert user.dta_nascimento is None
    assert user.aceitou_termos_privacidade is False
    assert user.email_responsavel_legal is None
    assert user.consentimento_responsavel is False
    assert user.ativo is False
    app.state.email_service.send_email.assert_not_called()


@pytest.mark.asyncio
async def test_password_pending_guardian_correction_preserves_state_and_mail(session: AsyncSession) -> None:
    """The central guardian updater closes the password-flow bypass too."""
    app = _build_arena_app(session)
    block_domains(app, "mailinator.com")
    form = _signup_form(name="Minor", email="minor@test.example")
    form.update(date_of_birth=_birth_date_for_age(15), email_responsavel_legal="guardian@test.example")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.post("/auth/signup", data=form)).status_code == 303
        user = await _user_by_email(session, form["email"])
        assert user is not None
        generation = user.consent_generation
        before = len(cast(Any, app.state.email_service.provider).get_sent_emails())

        @app.get("/test-pending")
        async def pending(request: Request) -> dict[str, bool]:
            request.session["pending_parental_uid"] = user.id
            return {"ok": True}

        await client.get("/test-pending")
        response = await client.post(
            "/auth/update-parental-email", data={"email_responsavel_legal": "g@mailinator.com"}
        )
        assert response.status_code == 303
        login = await client.get("/auth/login")
        assert "non-disposable email address for your parent" in login.text
    await session.refresh(user)
    assert user.email_responsavel_legal == "guardian@test.example"
    assert user.consent_generation == generation
    assert user.consentimento_responsavel is False
    assert len(cast(Any, app.state.email_service.provider).get_sent_emails()) == before
