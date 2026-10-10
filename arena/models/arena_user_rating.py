#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""ORM model for the rating and streak state derived per Arena user."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from arena.database import ArenaBase
from shared.db_schema.arena import arena_user_ratings as arena_user_ratings_table

if TYPE_CHECKING:
    from arena.models.arena_users import ArenaUser


class ArenaUserRating(ArenaBase):
    """Rating and streak state written by the rating worker (1:1 with ArenaUser).

    Keeping these values outside ``arena_users`` stops periodic recomputations
    from touching the account row or its ``updated_at``.

    Attributes:
        user_id: FK and primary key to arena_users.
        dta_rating_update: Time of the last rating recomputation.
        user_rating: Computed rating score.
        solved_problems: Number of problems counted by the rating loop.
        current_streak: Consecutive solve-day streak ending at ``last_ac_date``.
        longest_streak: Longest solve-day run ever achieved.
        last_ac_date: Local date of the most recent accepted submission.
        user: Back-reference to the owning ArenaUser.
    """

    __table__ = arena_user_ratings_table

    user_id: Mapped[str]
    dta_rating_update: Mapped[datetime | None]
    user_rating: Mapped[int | None]
    solved_problems: Mapped[int | None]
    current_streak: Mapped[int]
    longest_streak: Mapped[int]
    last_ac_date: Mapped[date | None]

    user: Mapped[ArenaUser] = relationship(
        "ArenaUser",
        back_populates="rating_state",
        foreign_keys=[arena_user_ratings_table.c.user_id],
    )
