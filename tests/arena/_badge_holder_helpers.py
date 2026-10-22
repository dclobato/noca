#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Shared builders for the badge-holders service and route tests.

Every badge row needs a real submission (``submission_id`` is ``NOT NULL``), but
nothing ties that submission to the holder, so one anchor submission serves a
whole population and hundreds of holders cost a single flush.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_badges import ArenaUserBadge
from arena.models.arena_users import ArenaUser
from shared.db_schema.arena import arena_problems, arena_submissions
from shared.enumerations import ArenaBadge, ArenaRole
from tests.arena.test_arena_badges import _create_submission

ADULT_DOB = date(1990, 1, 1)


def utc_today() -> date:
    """Return the date both forms of the age shield treat as today."""
    return datetime.now(UTC).date()


def new_user(**overrides: Any) -> ArenaUser:
    """Build (not persist) a publicly visible adult; ``overrides`` change any column.

    Args:
        **overrides: Column values replacing the visible-adult defaults.

    Returns:
        ArenaUser: An unsaved user.
    """
    marker = uuid.uuid4().hex[:12]
    values: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "nome": f"Legal Name {marker}",
        "username": f"holder-{marker}",
        "email_normalizado": f"{marker}@test.example",
        "password_hash": "pbkdf2:sha256:1000$holder$testhash",
        "role": ArenaRole.ARENA_USER,
        "ativo": True,
        "email_confirmado": True,
        "dta_nascimento": ADULT_DOB,
        "consentimento_responsavel": True,
        "aceitou_termos_privacidade": True,
        "com_foto": False,
        "usa_2fa": False,
        "precisa_trocar_senha": False,
        "session_version": 0,
        "public_profile": True,
        "ranking_visible": True,
        "full_name_public": False,
    }
    values.update(overrides)
    return ArenaUser(**values)


async def anchor_submission(session: AsyncSession) -> str:
    """Persist one submission that any number of badge rows may name.

    Args:
        session: Async database session.

    Returns:
        str: The submission id.
    """
    owner = new_user()
    session.add(owner)
    await session.flush()
    submission_id = await _create_submission(session, owner)
    # Enabled, so the public profile's problem provenance link renders too.
    problem_id = select(arena_submissions.c.problem_id).where(arena_submissions.c.id == submission_id)
    await session.execute(
        arena_problems.update().where(arena_problems.c.id == problem_id.scalar_subquery()).values(enabled=True)
    )
    return submission_id


async def award(
    session: AsyncSession,
    users: list[ArenaUser],
    submission_id: str,
    badge: ArenaBadge = ArenaBadge.HELLO_WORLD,
) -> list[ArenaUser]:
    """Persist ``users`` (if new) and award each of them ``badge``.

    Args:
        session: Async database session.
        users: Users to hold the badge.
        submission_id: Anchor submission for every row.
        badge: The badge to award.

    Returns:
        list[ArenaUser]: The same users, committed.
    """
    session.add_all(users)
    await session.flush()
    session.add_all(ArenaUserBadge(user_id=user.id, badge=badge, submission_id=submission_id) for user in users)
    await session.commit()
    return users


def visibility_matrix() -> dict[str, ArenaUser]:
    """Return one unsaved user per visibility case, keyed by a readable label.

    The ``public_profile`` check constraint requires ``ranking_visible``, so the
    ranking-hidden case is necessarily private too.
    """
    today = utc_today()
    return {
        "visible adult": new_user(),
        "turns 18 today": new_user(dta_nascimento=today - relativedelta(years=18)),
        "private": new_user(public_profile=False),
        "ranking hidden": new_user(public_profile=False, ranking_visible=False),
        "inactive": new_user(ativo=False),
        "minor": new_user(dta_nascimento=today - relativedelta(years=15)),
        "turns 18 tomorrow": new_user(dta_nascimento=today - relativedelta(years=18) + relativedelta(days=1)),
        "missing birth date": new_user(dta_nascimento=None),
    }


VISIBLE_CASES = frozenset({"visible adult", "turns 18 today"})
