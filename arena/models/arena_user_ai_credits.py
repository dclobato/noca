#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM model for the per-user AI backend credit balance."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from arena.database import ArenaBase
from shared.db_schema.arena import arena_user_ai_credits as arena_user_ai_credits_table

if TYPE_CHECKING:
    from arena.models.arena_users import ArenaUser


class ArenaUserAiCredits(ArenaBase):
    """AI backend credit balance (1:1 with ArenaUser).

    Keeping the balance outside ``arena_users`` stops top-ups, consumption and
    refunds from touching the account row or its ``updated_at``. Movements are
    recorded in ``arena_ai_credit_transactions``.

    Attributes:
        user_id: FK and primary key to arena_users.
        ai_backend_credits: Credits available for the platform's backend API key (never negative).
        user: Back-reference to the owning ArenaUser.
    """

    __table__ = arena_user_ai_credits_table

    user_id: Mapped[str]
    ai_backend_credits: Mapped[int]

    user: Mapped[ArenaUser] = relationship(
        "ArenaUser",
        back_populates="ai_credit_state",
        foreign_keys=[arena_user_ai_credits_table.c.user_id],
    )
