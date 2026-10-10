#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Credential accessors for the Arena user model.

Holds the email, password, TOTP-secret and AI-API-key getter/setter pairs plus
the JWT token identity, all of which wrap a stored column with normalization,
hashing, or encryption. They are grouped here because they share one property:
assigning to them has side effects beyond the column being written.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped

if TYPE_CHECKING:
    from arena.models.arena_user_auth_state import ArenaUserAuthState


class MissingAuthStateError(RuntimeError):
    """Raised when a user has no ``arena_user_auth_state`` row.

    Authentication and session validation must fail closed instead of assuming
    default values such as ``session_version = 0``.
    """

    def __init__(self, user_id: str | None) -> None:
        super().__init__(f"Arena user {user_id} has no authentication state row")


def _utcnow() -> datetime:
    """Return current UTC datetime.

    Returns:
        datetime: Current UTC time as timezone-aware datetime.
    """
    return datetime.now(UTC)


class ArenaUserCredentialsMixin:
    """Provide credential accessors for the Arena user model."""

    id: Mapped[str]
    email_normalizado: Mapped[str]
    email_canonical: Mapped[str | None]
    password_hash: Mapped[str]
    password_is_placeholder: Mapped[bool]
    dta_ultima_alteracao_senha: Mapped[datetime | None]
    auth_state: Mapped[ArenaUserAuthState | None]
    _otp_secret: Mapped[str | None]
    _ai_api_key: Mapped[str | None]

    # ------------------------------------------------------------------
    # email getter/setter
    # ------------------------------------------------------------------

    @property
    def email(self) -> str:
        """Return the normalised email address.

        Returns:
            str: Normalised email.
        """
        return self.email_normalizado

    @email.setter
    def email(self, value: str) -> None:
        """Normalise and store the email address.

        Args:
            value: Raw email address to normalise.

        Raises:
            ValueError: If the email address is invalid.
        """
        from shared.services.email_validation import EmailValidationService

        try:
            self.email_normalizado = EmailValidationService.normalize(value)
            self.email_canonical = EmailValidationService.canonicalize(value)
        except ValueError as exc:
            raise ValueError(f"Invalid email address: {value}") from exc

    # ------------------------------------------------------------------
    # email_mascarado
    # ------------------------------------------------------------------

    @property
    def email_mascarado(self) -> str:
        """Return a masked email suitable for display (e.g. use***@ex****.com).

        Returns:
            str: Masked email address.
        """
        from shared.services.email_validation import EmailValidationService

        return EmailValidationService.mask(self.email_normalizado)

    # ------------------------------------------------------------------
    # password getter/setter
    # ------------------------------------------------------------------

    @property
    def password(self) -> str:
        """Return the stored password hash.

        Returns:
            str: Werkzeug password hash.
        """
        return self.password_hash

    @password.setter
    def password(self, value: str) -> None:
        """Hash and store a new password.

        Sets password_hash, clears password_is_placeholder and stamps
        dta_ultima_alteracao_senha. The authentication state (forced-change flag
        and session_version) lives in ``arena_user_auth_state`` and is updated
        atomically by ``user_auth_state_service.apply_password_change``; every
        existing-user caller must go through that service. A changed hash also
        changes ``get_token_id()``, so old tokens are rejected regardless.

        This is the only path in the codebase that writes password_hash, which is
        why clearing password_is_placeholder belongs here: an account created by a
        Google-first signup becomes password-capable the moment a real password is
        set, whether through the reset flow or the change-password form, with no
        caller obliged to remember to clear the flag.

        Args:
            value: Plaintext password.
        """
        from werkzeug.security import generate_password_hash

        self.password_hash = generate_password_hash(value)
        self.password_is_placeholder = False
        self.dta_ultima_alteracao_senha = _utcnow()

    def check_password(self, password: str) -> bool:
        """Verify a plaintext password against the stored hash.

        Args:
            password: Plaintext password to verify.

        Returns:
            bool: True if the password matches.
        """
        from werkzeug.security import check_password_hash

        return check_password_hash(str(self.password_hash), password)

    @property
    def has_usable_password(self) -> bool:
        """Whether this account can be logged into with a password.

        False only for an account created by a Google-first signup that has not
        since set a password. Such an account holds a real Werkzeug hash of a
        random secret -- so get_token_id() and session_version behave exactly as
        for any other account -- but no password can ever match it.

        Returns:
            bool: True when password login is possible for this account.
        """
        return not self.password_is_placeholder

    # ------------------------------------------------------------------
    # otp_secret getter/setter
    # ------------------------------------------------------------------

    @property
    def otp_secret(self) -> str | None:
        """Return the decrypted OTP secret.

        Returns:
            str | None: Decrypted TOTP secret, or None if not set.
        """
        return self._otp_secret

    @otp_secret.setter
    def otp_secret(self, value: str | None) -> None:
        """Store the OTP secret (encrypted at rest by EncryptedString).

        Args:
            value: Plaintext TOTP secret, or None to clear.
        """
        self._otp_secret = value

    # ------------------------------------------------------------------
    # ai_api_key getter/setter
    # ------------------------------------------------------------------

    @property
    def ai_api_key(self) -> str | None:
        """Return the decrypted AI provider API key.

        Returns:
            str | None: Decrypted API key, or None if not set.
        """
        return self._ai_api_key

    @ai_api_key.setter
    def ai_api_key(self, value: str | None) -> None:
        """Store the AI provider API key (encrypted at rest by EncryptedString).

        Args:
            value: Plaintext API key, or None to clear.
        """
        self._ai_api_key = value

    # ------------------------------------------------------------------
    # token identity
    # ------------------------------------------------------------------

    def get_token_id(self) -> str:
        """Return a compound token identity string for JWT subject claims.

        Combines the user ID, a suffix of the password hash, and the current
        session_version. Any JWT carrying an older session_version (after a
        password change) is automatically invalid.

        Returns:
            str: "{id}|{last_15_chars_of_hash}|{session_version}"

        Raises:
            MissingAuthStateError: When the user has no ``arena_user_auth_state`` row. A
                session version is never assumed.
        """
        if self.auth_state is None:
            raise MissingAuthStateError(self.id)
        return f"{self.id}|{self.password_hash[-15:]}|{self.auth_state.session_version}"
