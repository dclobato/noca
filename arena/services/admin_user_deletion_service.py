#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Atomic account erasure with explicit retention exceptions; caller commits."""

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import delete, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from arena.config import settings
from arena.services.admin_user_transfer_service import AccountDeletionError, TransferRecipient, transfer_owned_content
from arena.services.user_auth_state_service import next_session_version_expression
from arena.services.user_throttle_hash_service import hashes_for_identity
from shared.db_schema.arena import (
    arena_problem_solvers,
    arena_problem_statistics,
    arena_submission_judgments,
    arena_submissions,
    arena_user_auth_state,
    arena_user_throttle_hashes,
    arena_username_reservations,
    arena_users,
    arena_worker_pause_state,
)
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import (
    lock_arena_derived_data,
    lock_arena_user,
    lock_arena_username,
    read_locked_arena_user,
)

# Reviewed policy inventory, deliberately not derived from metadata. The guard
# test fails when a new FK appears, even if it would happen to cascade safely.
USER_REFERENCE_POLICIES: dict[str, tuple[str, str]] = {
    "arena_announcement_acknowledgments.user_id": ("CASCADE", "delete"),
    "arena_backup_2fa.arena_user_id": ("CASCADE", "delete"),
    "arena_classes.teacher_id": ("RESTRICT", "transfer"),
    "arena_login_history.arena_user_id": ("CASCADE", "delete"),
    "arena_notifications.user_id": ("CASCADE", "delete"),
    "arena_problems.owner_id": ("RESTRICT", "transfer"),
    "arena_user_google_identities.user_id": ("CASCADE", "delete"),
    "arena_user_ai_credits.user_id": ("CASCADE", "delete"),
    "arena_user_auth_state.user_id": ("CASCADE", "delete"),
    "arena_user_rating_history.user_id": ("CASCADE", "delete"),
    "arena_user_ratings.user_id": ("CASCADE", "delete"),
    "arena_user_reputation.user_id": ("CASCADE", "delete"),
    "arena_user_statistics.user_id": ("CASCADE", "delete"),
    "arena_user_submission_heatmap.user_id": ("CASCADE", "delete"),
    "arena_user_throttle_hashes.arena_user_id": ("CASCADE", "delete"),
    "arena_worker_command_audit.actor_user_id": ("SET NULL", "retain audit"),
    "arena_class_announcement_email_outbox.user_id": ("CASCADE", "delete"),
    "arena_class_announcement_recipients.user_id": ("CASCADE", "delete"),
    "arena_class_memberships.user_id": ("CASCADE", "delete"),
    "arena_class_registration_requests.decided_by_id": ("SET NULL", "clear attribution"),
    "arena_class_registration_requests.user_id": ("CASCADE", "delete"),
    "arena_problem_favorites.user_id": ("CASCADE", "delete"),
    "arena_problem_solvers.user_id": ("CASCADE", "delete"),
    "arena_problem_tried.user_id": ("CASCADE", "delete"),
    "arena_problem_set_problem_snapshots.user_id": ("CASCADE", "delete"),
    "arena_problem_set_result_snapshots.user_id": ("CASCADE", "delete"),
    "arena_problem_set_student_feedback.teacher_id": ("SET NULL", "clear attribution"),
    "arena_problem_set_student_feedback.student_id": ("CASCADE", "delete"),
    "arena_problem_set_user_snapshots.user_id": ("CASCADE", "delete"),
    "arena_problem_set_verdict_count_snapshots.user_id": ("CASCADE", "delete"),
    "arena_similarity_pairs.user_low_id": ("CASCADE", "delete"),
    "arena_similarity_pairs.user_high_id": ("CASCADE", "delete"),
    "arena_submissions.user_id": ("RESTRICT", "delete first"),
    "arena_ai_credit_transactions.user_id": ("CASCADE", "delete"),
    "arena_ai_credit_transactions.admin_id": ("SET NULL", "clear attribution"),
    "arena_ai_review_requests.user_id": ("CASCADE", "delete"),
    "arena_submission_teacher_feedback.teacher_id": ("SET NULL", "clear attribution"),
    "arena_user_badges.user_id": ("CASCADE", "delete"),
}


class AccountNotFoundError(AccountDeletionError):
    """The target disappeared before deletion acquired its lock."""


@dataclass(frozen=True)
class AccountDeletionResult:
    """Ephemeral post-commit work; no recipient data is persisted for delivery."""

    user_id: str
    username: str
    name: str
    email: str
    guardian_email: str | None
    problem_ids: tuple[str, ...]
    class_ids: tuple[str, ...]
    problem_owner_id: str | None
    class_teacher_id: str | None
    recipients: tuple[TransferRecipient, ...]
    submission_ids: tuple[str, ...]
    judgment_ids: tuple[str, ...]
    throttle_hashes: frozenset[str]


def _is_minor(birthday: date | None) -> bool:
    """Determine minor status at deletion using the stored birth date."""
    today = datetime.now(UTC).date()
    return (
        birthday is not None
        and today.year - birthday.year - ((today.month, today.day) < (birthday.month, birthday.day)) < 18
    )


async def delete_account(
    session: AsyncSession,
    *,
    admin_id: str,
    user_id: str,
    problem_owner_id: str | None = None,
    class_teacher_id: str | None = None,
) -> AccountDeletionResult:
    """Deactivate, transfer, reserve and erase in one caller-owned transaction.

    Args:
        session: Open session; the caller must roll back on any error.
        admin_id: Acting admin, revalidated under lock independently of JWT state.
        user_id: Account to delete; never the acting admin.
        problem_owner_id: Replacement for all owned problems, when needed.
        class_teacher_id: Replacement judge for all owned classes, when needed.

    Returns:
        Immutable identifiers and recipient snapshots for post-commit work.

    Raises:
        AccountDeletionError: Invalid actor, target, or ownership replacement.
        AccountNotFoundError: Target no longer exists.
    """
    if user_id == admin_id:
        raise AccountDeletionError("You cannot delete your own account.")
    await lock_arena_derived_data(session)
    username = await session.scalar(select(arena_users.c.username).where(arena_users.c.id == user_id))
    if username is None:
        raise AccountNotFoundError("User not found")
    await lock_arena_username(session, username)
    users = {}
    identifiers = {identifier for identifier in (admin_id, user_id, problem_owner_id, class_teacher_id) if identifier}
    for identifier in sorted(identifiers):
        # The lock returns an id only. This flow also decides on the account's
        # data, so it reads the full row -- encrypted columns included -- under
        # the lock it has just taken.
        if await lock_arena_user(session, identifier) is None:
            continue
        row = await read_locked_arena_user(session, identifier)
        if row is not None:
            users[identifier] = row
    admin, target = users.get(admin_id), users.get(user_id)
    if admin is None or admin.role != ArenaRole.ARENA_ADMIN or not admin.ativo:
        raise AccountDeletionError("Your administrator access is no longer available.")
    if target is None:
        raise AccountNotFoundError("User not found")
    if target.role == ArenaRole.ARENA_ADMIN:
        raise AccountDeletionError("Demote this administrator before deleting the account.")
    if target.username != username:
        raise AccountDeletionError("The username changed. Reload the profile and retry deletion.")

    # Core deletion must not leave an identity-mapped target or loaded dependent
    # graph waiting to flush.
    for instance in list(session.identity_map.values()):
        state = inspect(instance, raiseerr=False)
        if state is not None and state.mapper.local_table is arena_users and state.identity == (user_id,):
            session.expunge(instance)
    # This belt-and-braces revocation is intentionally in the atomic deletion
    # transaction: rollback restores it, while concurrent writers wait on the
    # locked row and observe the final deletion.
    await session.execute(update(arena_users).where(arena_users.c.id == user_id).values(ativo=False))
    # A missing state row must not block a deletion (it is the repair path), so this
    # plain UPDATE touches zero rows instead of raising.
    await session.execute(
        update(arena_user_auth_state)
        .where(arena_user_auth_state.c.user_id == user_id)
        .values(session_version=next_session_version_expression())
    )
    problem_ids, class_ids, recipients = await transfer_owned_content(
        session,
        target,
        users,
        problem_owner_id,
        class_teacher_id,
    )
    submission_ids = tuple(
        await session.scalars(select(arena_submissions.c.id).where(arena_submissions.c.user_id == user_id))
    )
    judgment_ids = tuple(
        await session.scalars(
            select(arena_submission_judgments.c.id).where(
                arena_submission_judgments.c.submission_id.in_(
                    select(arena_submissions.c.id).where(arena_submissions.c.user_id == user_id)
                )
            )
        )
    )
    hashes = frozenset(
        await session.scalars(
            select(arena_user_throttle_hashes.c.identifier_hash).where(
                arena_user_throttle_hashes.c.arena_user_id == user_id
            )
        )
    ) | hashes_for_identity(user_id, target.email_normalizado, target.email_canonical, secret=settings.JWT_SECRET_KEY)
    affected = set(problem_ids)
    affected.update(
        await session.scalars(select(arena_submissions.c.problem_id).where(arena_submissions.c.user_id == user_id))
    )
    affected.update(
        await session.scalars(
            select(arena_problem_solvers.c.problem_id).where(arena_problem_solvers.c.user_id == user_id)
        )
    )
    # Also cover a stale snapshot whose original submission/solver is already gone.
    await session.execute(
        delete(arena_problem_statistics).where(
            or_(
                arena_problem_statistics.c.problem_id.in_(affected),
                arena_problem_statistics.c.data["first_solver"]["user_id"].as_string() == user_id,
                arena_problem_statistics.c.data["last_solver"]["user_id"].as_string() == user_id,
            )
        )
    )
    await session.execute(arena_username_reservations.insert().values(username=username))
    pause_actor_labels = tuple(value for value in (target.email_normalizado, target.email_canonical) if value)
    await session.execute(
        update(arena_worker_pause_state)
        .where(arena_worker_pause_state.c.paused_by.in_(pause_actor_labels))
        .values(paused_by=None)
    )
    await session.execute(delete(arena_submissions).where(arena_submissions.c.user_id == user_id))
    await session.execute(delete(arena_users).where(arena_users.c.id == user_id))
    return AccountDeletionResult(
        user_id,
        username,
        target.nome,
        target.email_normalizado,
        target.email_responsavel_legal if _is_minor(target.dta_nascimento) else None,
        problem_ids,
        class_ids,
        problem_owner_id,
        class_teacher_id,
        recipients,
        submission_ids,
        judgment_ids,
        hashes,
    )
