#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Builders shared by the class notice-board tests (issue #290)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_users import ArenaUser
from arena.services import arena_class_board_service, arena_class_membership_service
from arena.services.arena_class_board_service import PublishedClassAnnouncement
from arena.services.arena_class_service import create_class
from shared.db_schema.arena import arena_class_announcement_recipients, arena_class_announcements
from shared.enumerations import ArenaRole

TODAY = date.today()


async def make_user(
    session: AsyncSession, role: ArenaRole = ArenaRole.ARENA_USER, name: str | None = None
) -> ArenaUser:
    """Create and flush a minimal Arena user with unique identifiers."""
    tag = uuid.uuid4().hex[:10]
    user = ArenaUser(
        nome=name or f"User {tag}",
        email_normalizado=f"board-{tag}@test.example",
        password_hash="x",
        role=role,
        ativo=True,
        email_confirmado=True,
        dta_nascimento=date(2000, 1, 1),
        consentimento_responsavel=True,
        session_version=0,
    )
    session.add(user)
    await session.flush()
    return user


async def make_class(
    session: AsyncSession,
    teacher: ArenaUser,
    *,
    starts_on: date = TODAY,
    finishes_on: date | None = None,
    allow_self_registration: bool = False,
) -> str:
    """Create a class owned by ``teacher`` and return its id."""
    arena_class = await create_class(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        name=f"Class {uuid.uuid4().hex[:6]}",
        starts_on=starts_on,
        finishes_on=finishes_on or starts_on + timedelta(days=30),
        allow_self_registration=allow_self_registration,
    )
    return str(arena_class.id)


async def enroll(
    session: AsyncSession, teacher: ArenaUser, class_id: str, *students: ArenaUser, on: date = TODAY
) -> None:
    """Enrol students through the real direct-assignment service."""
    await arena_class_membership_service.assign_users(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=class_id,
        user_ids=[student.id for student in students],
        on_date=on,
    )


async def remove(
    session: AsyncSession, teacher: ArenaUser, class_id: str, student: ArenaUser, *, on: date = TODAY
) -> None:
    """Remove a student through the real removal service."""
    await arena_class_membership_service.remove_users(
        session,
        actor_id=teacher.id,
        actor_role=teacher.role,
        class_id=class_id,
        user_ids=[student.id],
        on_date=on,
    )


async def publish(
    session: AsyncSession,
    actor: ArenaUser,
    class_id: str,
    *,
    title: str = "Notice",
    body: str = "Body of the notice.",
    confirmed: bool = True,
    **options: Any,
) -> PublishedClassAnnouncement:
    """Publish a notice through the real publication service."""
    return await arena_class_board_service.publish_class_announcement(
        session,
        actor_id=actor.id,
        actor_role=actor.role,
        actor_label=actor.nome,
        class_id=class_id,
        title=title,
        body=body,
        permanence_confirmed=confirmed,
        **options,
    )


async def recipients(session: AsyncSession, announcement_id: str) -> dict[str, Any]:
    """Return the recipient rows of a notice keyed by user id."""
    table = arena_class_announcement_recipients
    rows = (await session.execute(select(table).where(table.c.announcement_id == announcement_id))).mappings().all()
    return {row["user_id"]: row for row in rows}


async def stamp(session: AsyncSession, announcement_id: str, user_id: str, **values: datetime | None) -> None:
    """Set view/acknowledgment timestamps directly; their services belong to later slices."""
    table = arena_class_announcement_recipients
    await session.execute(
        update(table).where(table.c.announcement_id == announcement_id, table.c.user_id == user_id).values(**values)
    )


async def notice_count(session: AsyncSession, class_id: str) -> int:
    """Return how many notices a class has."""
    table = arena_class_announcements
    return len((await session.execute(select(table.c.id).where(table.c.class_id == class_id))).all())
