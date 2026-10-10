#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM model for the per-user authentication state kept outside ``arena_users``."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from arena.database import ArenaBase
from shared.db_schema.arena import arena_user_auth_state as arena_user_auth_state_table

if TYPE_CHECKING:
    from arena.models.arena_users import ArenaUser


class ArenaUserAuthState(ArenaBase):
    """Login, OTP-replay, session-version and forced-password-change state (1:1 with ArenaUser).

    Keeping these frequently written values outside ``arena_users`` stops logins,
    OTP use and session invalidation from touching the account row or its
    ``updated_at``. A user without this row cannot authenticate.

    Attributes:
        user_id: FK and primary key to arena_users.
        ultimo_login: Time of the most recent successful login.
        ultimo_otp: Last accepted TOTP code, to reject replays.
        session_version: Counter embedded in the JWT identity; bumping it revokes sessions.
        precisa_trocar_senha: Whether the next login must change the password.
        dta_marcacao_troca_senha: When the forced-change flag was set.
        user: Back-reference to the owning ArenaUser.
    """

    __table__ = arena_user_auth_state_table

    user_id: Mapped[str]
    ultimo_login: Mapped[datetime | None]
    ultimo_otp: Mapped[str | None]
    session_version: Mapped[int]
    precisa_trocar_senha: Mapped[bool]
    dta_marcacao_troca_senha: Mapped[datetime | None]

    user: Mapped[ArenaUser] = relationship(
        "ArenaUser",
        back_populates="auth_state",
        foreign_keys=[arena_user_auth_state_table.c.user_id],
    )
