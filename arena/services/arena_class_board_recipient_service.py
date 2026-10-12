#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Materialized recipients of class notices and the lock that orders them.

A recipient row ``(notice, user)`` is written at two moments only: when a notice
is published, for every member active at that instant, and when a user is
enrolled, for every notice the class already has. Removing a membership writes
nothing here, so first views and acknowledgments survive it and a re-entry only
fills the pairs that are still missing.

**Serialization.** Publication, direct enrolment, approval of a registration
request and removal all call :func:`lock_class_board` before they read the
membership of the class. It is an advisory transaction lock keyed by the class,
not a row lock on ``arena_classes``. Account deletion locks user rows first and
then rewrites ``arena_classes.teacher_id`` (teacher transfer); a class row lock
held here while recipient inserts take key-share locks on users would run in the
opposite order and could deadlock against it. Deletion never takes the advisory
lock, so that cycle cannot form. PostgreSQL runs these transactions in READ
COMMITTED: every statement issued after the lock is granted sees what the
previous holder committed, which is what makes "whoever locks second sees the
first one's rows" true. SQLite needs no lock; it has a single writer.

**Account lifecycle.** Recipient rows are descendants of accounts. Before
inserting them, :func:`lock_existing_users` locks the candidate accounts ``FOR
KEY SHARE`` in id order and returns only the ids still there. An account being
deleted concurrently is waited for and then skipped, instead of failing the
whole publication on a foreign-key error. Deletion locks its accounts in sorted
id order as well, so both sides follow one order. Enrolment and removal take
these account locks before they write a membership row, never after: deletion
holds the account lock while it cascade-deletes that account's memberships.

Functions never commit; the caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import exists, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import (
    arena_class_announcement_recipients,
    arena_class_announcements,
    arena_users,
)
from shared.services.arena_account_lifecycle import acquire_arena_transaction_lock
from shared.services.arena_query_helpers import active_class_members_subquery


async def lock_class_board(session: AsyncSession, class_id: str) -> None:
    """Serialize notice publication and membership changes of one class until commit.

    Args:
        session: Session running the caller's transaction.
        class_id: UUID of the ``arena_classes`` row.
    """
    await acquire_arena_transaction_lock(session, f"arena:class-board:{class_id}")


async def lock_existing_users(session: AsyncSession, user_ids: Sequence[str]) -> list[str]:
    """Lock the given accounts against deletion and return the ones that still exist.

    Args:
        session: Session running the caller's transaction.
        user_ids: Candidate account ids.

    Returns:
        list[str]: Ids of the accounts that exist, in id order.
    """
    if not user_ids:
        return []
    stmt = (
        select(arena_users.c.id)
        .where(arena_users.c.id.in_(list(user_ids)))
        .order_by(arena_users.c.id)
        .with_for_update(read=True, key_share=True)
    )
    return list(await session.scalars(stmt))


async def list_active_member_ids(session: AsyncSession, class_id: str) -> list[str]:
    """Return the ids of the users whose latest membership row in the class is ACTIVE."""
    active = active_class_members_subquery().subquery()
    return list(await session.scalars(select(active.c.user_id).where(active.c.class_id == class_id)))


async def resolve_publication_audience(session: AsyncSession, class_id: str) -> list[str]:
    """Return the active members of a class that still exist, locked against deletion.

    The caller must hold :func:`lock_class_board` for the class.

    Args:
        session: Session running the publishing transaction.
        class_id: Class being published to.

    Returns:
        list[str]: Ids of the users a notice published now is addressed to, in id order.
    """
    return await lock_existing_users(session, await list_active_member_ids(session, class_id))


async def materialize_for_publication(
    session: AsyncSession,
    *,
    announcement_id: str,
    class_id: str,
    required: bool,
    added_at: datetime,
    recipient_ids: list[str] | None = None,
) -> list[str]:
    """Address a notice being published to every currently active member.

    The caller must hold :func:`lock_class_board` for the class.

    Args:
        session: Session running the publishing transaction.
        announcement_id: Id of the notice just inserted.
        class_id: Class the notice belongs to.
        required: The notice's compulsory flag, copied into each row.
        added_at: Publication instant, stored as the inclusion time.
        recipient_ids: Audience already resolved and locked with
            :func:`resolve_publication_audience`; resolved here when omitted.

    Returns:
        list[str]: Ids of the users that became recipients, in id order.
    """
    if recipient_ids is None:
        recipient_ids = await resolve_publication_audience(session, class_id)
    if recipient_ids:
        await session.execute(
            insert(arena_class_announcement_recipients),
            [
                {
                    "announcement_id": announcement_id,
                    "user_id": user_id,
                    "required": required,
                    "added_at": added_at,
                }
                for user_id in recipient_ids
            ],
        )
    return recipient_ids


async def materialize_for_enrolment(
    session: AsyncSession,
    *,
    class_id: str,
    user_ids: Sequence[str],
    added_at: datetime,
) -> None:
    """Address every existing notice of a class to users being enrolled in it.

    Only missing pairs are inserted: a returning student keeps the rows, first
    views and acknowledgments of the previous stay. The caller must hold
    :func:`lock_class_board` for the class and must have locked the accounts
    with :func:`lock_existing_users` before writing their membership rows;
    locking them only here, after those writes, could deadlock against an
    account deletion waiting to cascade-delete the same rows.

    Args:
        session: Session running the enrolment transaction.
        class_id: Class the users are being enrolled in.
        user_ids: Users whose membership is becoming ACTIVE, already locked.
        added_at: Enrolment instant, stored as the inclusion time.
    """
    enrolled_ids = list(user_ids)
    if not enrolled_ids:
        return
    already_there = exists().where(
        arena_class_announcement_recipients.c.announcement_id == arena_class_announcements.c.id,
        arena_class_announcement_recipients.c.user_id == arena_users.c.id,
    )
    missing_pairs = (
        select(
            arena_class_announcements.c.id,
            arena_users.c.id,
            arena_class_announcements.c.required,
            literal(added_at, type_=arena_class_announcement_recipients.c.added_at.type),
        )
        .select_from(arena_class_announcements.join(arena_users, arena_users.c.id.in_(enrolled_ids)))
        .where(arena_class_announcements.c.class_id == class_id, ~already_there)
    )
    await session.execute(
        insert(arena_class_announcement_recipients).from_select(
            ["announcement_id", "user_id", "required", "added_at"],
            missing_pairs,
        )
    )
