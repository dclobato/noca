#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared email policy for account creation and guardian-email replacement."""

from __future__ import annotations

from typing import Literal

from arena.services.disposable_email_service import DisposableEmailService
from arena.services.user_service import UserOperationStatus, UserServiceResult
from shared.services.email_validation import EmailValidationService


async def validate_signup_email(
    email: str,
    service: DisposableEmailService,
    *,
    field: Literal["email", "email_responsavel_legal"] = "email",
) -> UserServiceResult | None:
    """Return a typed refusal for malformed or disposable addresses.

    Args:
        email: Submitted user or guardian address.
        service: Valkey-backed disposable domain checker.
        field: Form field to identify in the error result.

    Returns:
        An error result, or None when the address passes or the list is unavailable.
    """
    try:
        normalized = EmailValidationService.normalize(email)
        disposable = await service.check(normalized)
    except ValueError:
        return UserServiceResult(status=UserOperationStatus.INVALID_EMAIL, extra_data={"field": field})
    if disposable is True:
        return UserServiceResult(status=UserOperationStatus.DISPOSABLE_EMAIL, extra_data={"field": field})
    return None


def signup_email_failure_message(result: UserServiceResult) -> str:
    """Explain an email refusal using the field identified by the service."""
    guardian = result.extra_data is not None and result.extra_data.get("field") == "email_responsavel_legal"
    if result.status == UserOperationStatus.DISPOSABLE_EMAIL:
        if guardian:
            return "Use a non-disposable email address for your parent or legal guardian."
        return "Disposable email addresses are not allowed. Use a permanent email address."
    if guardian:
        return "Enter a valid parent or legal guardian email address."
    return "Enter a valid email address."
