#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Arena password reset and basic profile update service.

All database operations accept an ``AsyncSession`` so the caller controls
the transaction boundary.
"""

import logging
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from arena.email_templates import render_email
from arena.models.arena_user_credentials import MissingAuthStateError
from arena.models.arena_users import ArenaUser
from arena.services.token_service import ArenaTokenAction, JWTService
from arena.services.user_auth_state_service import apply_password_change
from arena.services.user_service import UserOperationStatus, UserServiceResult
from shared.services.email_providers import EmailProviderError
from shared.services.email_service import EmailService
from shared.services.email_validation import EmailValidationService

logger = logging.getLogger(__name__)

_RESET_PASSWORD_TIMEOUT = 3_600  # 1 hour in seconds


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def solicitar_reset_senha(
    email: str,
    session: AsyncSession,
    jwt_service: JWTService,
    email_service: EmailService,
    url_base: str,
) -> UserServiceResult:
    """Send a password-reset link to the user's email address.

    Always returns ``SUCCESS`` — even for unknown addresses — to prevent
    user enumeration through timing differences.

    Args:
        email: Email address of the account requesting a reset.
        session: Active async database session.
        jwt_service: Arena JWT service for reset-token creation.
        email_service: Email delivery service.
        url_base: Base URL used to build the reset link.

    Returns:
        UserServiceResult: Always ``SUCCESS`` from the caller's perspective.
    """
    try:
        normalizado = EmailValidationService.normalize(email)
    except ValueError:
        return UserServiceResult(status=UserOperationStatus.SUCCESS)

    result = await session.execute(select(ArenaUser).where(ArenaUser.email_normalizado == normalizado))
    usuario = result.scalar_one_or_none()
    if usuario is None:
        logger.warning("Password reset requested for unknown address: %s", normalizado)
        return UserServiceResult(status=UserOperationStatus.SUCCESS)

    token = jwt_service.criar(
        action=ArenaTokenAction.RESET_PASSWORD,
        sub=usuario.email_normalizado,
        expires_in=_RESET_PASSWORD_TIMEOUT,
    )
    url = f"{url_base.rstrip('/')}/auth/password-reset?token={token}"
    email_content = render_email("reset_password", nome=usuario.nome, url=url)
    # Budgeted per *recipient*: N addresses cannot be made to flood one victim,
    # and the route's IP throttle already bounds one requester. Every failure --
    # a spent budget or a provider outage -- stays behind the same neutral
    # SUCCESS, since a distinguishable answer would be the enumeration oracle
    # this function exists to close.
    try:
        await email_service.send_email(
            to_email=usuario.email_normalizado,
            to_name=usuario.nome,
            subject=email_content.subject,
            text_body=email_content.body,
            actor_key=f"recipient:{normalizado}",
        )
    except EmailProviderError as exc:
        logger.warning("Password reset email to %s not sent: %s", normalizado, exc)
        return UserServiceResult(status=UserOperationStatus.SUCCESS, user=usuario)
    logger.info("Password reset email sent to %s", normalizado)
    return UserServiceResult(status=UserOperationStatus.SUCCESS, user=usuario)


async def redefinir_senha_por_token(
    token: str,
    nova_senha: str,
    session: AsyncSession,
    jwt_service: JWTService,
) -> UserServiceResult:
    """Reset a user's password using the JWT from the reset link.

    Args:
        token: RESET_PASSWORD JWT from the email link.
        nova_senha: Plaintext replacement password (hashed by ``apply_password_change``).
        session: Active async database session.
        jwt_service: Arena JWT service for token validation.

    Returns:
        UserServiceResult: ``SUCCESS`` with the user, or an error status.
    """
    dados = jwt_service.validar(token)
    if not dados.valid:
        if dados.reason == "expired":
            return UserServiceResult(status=UserOperationStatus.TOKEN_EXPIRED, error_message="Token expired")
        return UserServiceResult(
            status=UserOperationStatus.INVALID_TOKEN,
            error_message=f"Invalid token: {dados.reason}",
        )
    if dados.action != ArenaTokenAction.RESET_PASSWORD:
        return UserServiceResult(status=UserOperationStatus.INVALID_TOKEN, error_message="Wrong token action")
    if not dados.sub:
        return UserServiceResult(status=UserOperationStatus.INVALID_TOKEN, error_message="Missing token subject")

    result = await session.execute(select(ArenaUser).where(ArenaUser.email_normalizado == dados.sub))
    usuario = result.scalar_one_or_none()
    if usuario is None:
        return UserServiceResult(status=UserOperationStatus.USER_NOT_FOUND, error_message="User not found")

    try:
        await apply_password_change(session, usuario, nova_senha)
        logger.info("Password reset for %s", usuario.email)
        return UserServiceResult(status=UserOperationStatus.SUCCESS, user=usuario)
    except MissingAuthStateError as exc:
        logger.error("Password reset blocked for %s: %s", usuario.email, exc)
        return UserServiceResult(status=UserOperationStatus.DATABASE_ERROR, error_message=str(exc))
    except SQLAlchemyError as exc:
        logger.error("Database error resetting password for %s: %s", usuario.email, exc)
        return UserServiceResult(status=UserOperationStatus.DATABASE_ERROR, error_message=str(exc))


async def atualizar_perfil(
    usuario: ArenaUser,
    session: AsyncSession,
    novo_nome: str | None = None,
    nova_dta_nascimento: date | None = None,
) -> UserServiceResult:
    """Update basic profile fields for a user.

    Only ``nome`` and ``dta_nascimento`` are handled here.  Photo and email
    changes require dedicated service calls.

    Args:
        usuario: Arena user whose profile is being updated.
        session: Active async database session.
        novo_nome: Replacement display name (skipped when ``None`` or blank).
        nova_dta_nascimento: Replacement date of birth (skipped when ``None``).

    Returns:
        UserServiceResult: ``SUCCESS`` with the updated user, or an error.
    """
    try:
        if novo_nome and novo_nome.strip():
            usuario.nome = novo_nome.strip()
        if nova_dta_nascimento is not None:
            usuario.dta_nascimento = nova_dta_nascimento
        await session.flush()
        logger.info("Profile updated for %s", usuario.email)
        return UserServiceResult(status=UserOperationStatus.SUCCESS, user=usuario)
    except SQLAlchemyError as exc:
        logger.error("Database error updating profile for %s: %s", usuario.email, exc)
        return UserServiceResult(status=UserOperationStatus.DATABASE_ERROR, error_message=str(exc))
