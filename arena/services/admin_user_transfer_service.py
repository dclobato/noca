#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Preview and apply ownership transfers for account deletion; never commit."""

from dataclasses import dataclass

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db_schema.arena import arena_classes, arena_problems, arena_users
from shared.enumerations import ArenaRole


class AccountDeletionError(ValueError):
    """A deletion failed validation and must leave the database unchanged."""


@dataclass(frozen=True)
class TransferRecipient:
    """Minimal identity used in the modal and post-commit notification."""

    id: str
    name: str
    email: str


@dataclass(frozen=True)
class DeletionPreview:
    """Counts and eligible recipients; all choices are revalidated on POST."""

    problem_count: int
    class_count: int
    problem_owners: tuple[TransferRecipient, ...]
    teachers: tuple[TransferRecipient, ...]

    @property
    def missing_recipients(self) -> bool:
        """Whether an administrator must configure a recipient before deleting."""
        return bool((self.problem_count and not self.problem_owners) or (self.class_count and not self.teachers))


async def deletion_preview(session: AsyncSession, user_id: str) -> DeletionPreview:
    """Load content counts and distinct, active recipient choices for the modal."""
    problem_count = (
        await session.scalar(
            select(func.count()).select_from(arena_problems).where(arena_problems.c.owner_id == user_id)
        )
        or 0
    )
    class_count = (
        await session.scalar(
            select(func.count()).select_from(arena_classes).where(arena_classes.c.teacher_id == user_id)
        )
        or 0
    )
    owners: list[TransferRecipient] = []
    teachers: list[TransferRecipient] = []
    if problem_count or class_count:
        rows = (
            await session.execute(
                select(
                    arena_users.c.id,
                    arena_users.c.nome,
                    arena_users.c.email_normalizado,
                    arena_users.c.role,
                    arena_users.c.can_edit,
                )
                .where(
                    arena_users.c.id != user_id,
                    arena_users.c.ativo.is_(True),
                    or_(
                        arena_users.c.role.in_([ArenaRole.ARENA_ADMIN, ArenaRole.ARENA_JUDGE]),
                        arena_users.c.can_edit.is_(True),
                    ),
                )
                .order_by(func.lower(arena_users.c.nome), arena_users.c.id)
            )
        ).mappings()
        for row in rows:
            recipient = TransferRecipient(row.id, row.nome, row.email_normalizado)
            if row.role == ArenaRole.ARENA_ADMIN or row.can_edit:
                owners.append(recipient)
            if row.role == ArenaRole.ARENA_JUDGE:
                teachers.append(recipient)
    return DeletionPreview(problem_count, class_count, tuple(owners), tuple(teachers))


def validate_recipient(row: RowMapping | None, *, teacher: bool) -> TransferRecipient:
    """Validate a locked recipient against the ownership permission contract."""
    label = "class teacher" if teacher else "problem owner"
    if row is None or not row.ativo:
        raise AccountDeletionError(f"Select an active replacement {label}.")
    allowed = row.role == ArenaRole.ARENA_JUDGE if teacher else row.role == ArenaRole.ARENA_ADMIN or row.can_edit
    if not allowed:
        raise AccountDeletionError(f"The selected replacement {label} is no longer eligible.")
    return TransferRecipient(row.id, row.nome, row.email_normalizado)


async def transfer_owned_content(
    session: AsyncSession,
    target: RowMapping,
    users: dict[str, RowMapping],
    problem_owner_id: str | None,
    class_teacher_id: str | None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[TransferRecipient, ...]]:
    """Transfer content after locking users, retaining the original author credit."""
    problem_ids = tuple(
        await session.scalars(select(arena_problems.c.id).where(arena_problems.c.owner_id == target.id))
    )
    class_ids = tuple(await session.scalars(select(arena_classes.c.id).where(arena_classes.c.teacher_id == target.id)))
    recipients: list[TransferRecipient] = []
    for ids, recipient_id, teacher in ((problem_ids, problem_owner_id, False), (class_ids, class_teacher_id, True)):
        if not ids:
            continue
        if recipient_id == target.id:
            raise AccountDeletionError("The replacement must be a different account.")
        recipient = validate_recipient(users.get(recipient_id or ""), teacher=teacher)
        recipients.append(recipient)
        if teacher:
            await session.execute(
                update(arena_classes).where(arena_classes.c.id.in_(ids)).values(teacher_id=recipient.id)
            )
        else:
            await session.execute(
                update(arena_problems)
                .where(arena_problems.c.id.in_(ids))
                .values(
                    owner_id=recipient.id,
                    author=case(
                        (arena_problems.c.author_is_owner.is_(True), target.nome), else_=arena_problems.c.author
                    ),
                    author_is_owner=False,
                )
            )
    return problem_ids, class_ids, tuple(recipients)
