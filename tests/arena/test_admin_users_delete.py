#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Account-deletion behavior and schema-policy coverage."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

import arena.models.arena_classes  # noqa: F401
import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.routes import admin_users_delete
from arena.services.account_deletion_notification_service import send_account_deletion_notifications
from arena.services.admin_user_deletion_service import USER_REFERENCE_POLICIES, AccountDeletionResult, delete_account
from arena.services.admin_user_transfer_service import AccountDeletionError, TransferRecipient, deletion_preview
from shared.db_schema import metadata
from shared.db_schema.arena import (
    arena_classes,
    arena_problems,
    arena_username_reservations,
    arena_users,
)
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.arena.test_admin_users import _create_arena_user


def test_every_arena_user_foreign_key_has_an_explicit_deletion_policy() -> None:
    """Force schema changes to make account-erasure handling an explicit decision."""
    actual = {
        f"{table.name}.{foreign_key.parent.name}": (
            foreign_key.ondelete or "",
            USER_REFERENCE_POLICIES.get(f"{table.name}.{foreign_key.parent.name}", ("", ""))[1],
        )
        for table in metadata.sorted_tables
        for foreign_key in table.foreign_keys
        if foreign_key.target_fullname == "arena_users.id"
    }
    assert actual == USER_REFERENCE_POLICIES


@pytest.mark.asyncio
async def test_same_recipient_gets_one_transfer_notice_with_each_count_once() -> None:
    """Do not double transfer counts when one account receives both content groups."""
    recipient = TransferRecipient("replacement-1", "Replacement", "replacement@test.example")
    result = AccountDeletionResult(
        user_id="deleted-1",
        username="deleted-user",
        name="Deleted User",
        email="deleted@test.example",
        guardian_email=None,
        problem_ids=("problem-1",),
        class_ids=("class-1",),
        problem_owner_id=recipient.id,
        class_teacher_id=recipient.id,
        recipients=(recipient, recipient),
        submission_ids=(),
        judgment_ids=(),
        throttle_hashes=frozenset(),
    )
    email_service = MagicMock(send_email=AsyncMock(return_value=MagicMock(success=True)))

    outcome = await send_account_deletion_notifications(result, email_service, admin_id="admin-1")

    assert (outcome.attempted, outcome.accepted) == (2, 2)
    assert email_service.send_email.await_count == 2
    transfer_message = email_service.send_email.await_args_list[1].kwargs
    assert transfer_message["to_email"] == recipient.email
    assert "1 problem(s) and 1 class(es)" in transfer_message["text_body"]
    assert "2 problem(s)" not in transfer_message["text_body"]
    assert "2 class(es)" not in transfer_message["text_body"]


@pytest.mark.asyncio
async def test_runtime_cleanup_reports_residual_queue_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cleanup reports failure when a Lua verification finds a remaining key."""
    runtime = MagicMock(eval=AsyncMock(side_effect=[1, 0]))
    request = MagicMock()
    request.app.state.valkey_runtime = runtime
    mark_offline = AsyncMock()
    unlock_hashes = AsyncMock()
    monkeypatch.setattr(admin_users_delete, "mark_user_offline", mark_offline)
    monkeypatch.setattr(admin_users_delete, "unlock_account_hashes", unlock_hashes)
    result = AccountDeletionResult(
        user_id="deleted-1",
        username="deleted-user",
        name="Deleted User",
        email="deleted@test.example",
        guardian_email=None,
        problem_ids=(),
        class_ids=(),
        problem_owner_id=None,
        class_teacher_id=None,
        recipients=(),
        submission_ids=("submission-1",),
        judgment_ids=("judgment-1",),
        throttle_hashes=frozenset({"hash-1"}),
    )

    assert await admin_users_delete._cleanup_runtime_state(request, result) is False
    assert runtime.eval.await_count == 2
    assert f"judge:lock:{result.judgment_ids[0]}" in runtime.eval.await_args_list[1].args
    mark_offline.assert_awaited_once()
    unlock_hashes.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_account_reserves_username_and_sends_notice(session: AsyncSession) -> None:
    admin = await _create_arena_user(
        session, name="Admin", email="admin-delete@test.example", role=ArenaRole.ARENA_ADMIN
    )
    target = await _create_arena_user(session, name="Target", email="target-delete@test.example")
    admin_id = admin.id
    target_id, target_username, target_email = target.id, target.username, target.email

    result = await delete_account(session, admin_id=admin_id, user_id=target_id)
    await session.commit()
    email_service = MagicMock(send_email=AsyncMock(return_value=MagicMock(success=True)))
    outcome = await send_account_deletion_notifications(result, email_service, admin_id=admin_id)

    assert await session.scalar(select(arena_users.c.id).where(arena_users.c.id == target_id)) is None
    assert (
        await session.scalar(
            select(arena_username_reservations.c.username).where(
                arena_username_reservations.c.username == target_username
            )
        )
        == target_username
    )
    assert (outcome.attempted, outcome.accepted) == (1, 1)
    assert email_service.send_email.call_args.kwargs["to_email"] == target_email


@pytest.mark.asyncio
async def test_delete_transfers_owned_content_and_preserves_author_credit(session: AsyncSession) -> None:
    admin = await _create_arena_user(
        session, name="Admin", email="admin-transfer@test.example", role=ArenaRole.ARENA_ADMIN
    )
    target = await _create_arena_user(
        session, name="Original Author", email="owner-delete@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    replacement = await _create_arena_user(
        session, name="Replacement", email="replacement@test.example", role=ArenaRole.ARENA_JUDGE, can_edit=True
    )
    problem_id = "00000000-0000-4000-8000-00000000d001"
    class_id = "00000000-0000-4000-8000-00000000d002"
    await session.execute(
        insert(arena_problems).values(
            id=problem_id,
            arena_number=987654,
            title="Transferred problem",
            owner_id=target.id,
            validator_type=ProblemValidatorType.STANDARD.value,
            problem_statement="Statement",
        )
    )
    await session.execute(
        insert(arena_classes).values(
            id=class_id,
            name="Transferred class",
            teacher_id=target.id,
            starts_on=date(2026, 1, 1),
            finishes_on=date(2026, 12, 31),
        )
    )
    await session.commit()

    await delete_account(
        session,
        admin_id=admin.id,
        user_id=target.id,
        problem_owner_id=replacement.id,
        class_teacher_id=replacement.id,
    )
    await session.commit()
    problem = (await session.execute(select(arena_problems).where(arena_problems.c.id == problem_id))).mappings().one()
    arena_class = (await session.execute(select(arena_classes).where(arena_classes.c.id == class_id))).mappings().one()
    assert (problem.owner_id, problem.author, problem.author_is_owner) == (
        replacement.id,
        "Original Author",
        False,
    )
    assert arena_class.teacher_id == replacement.id


@pytest.mark.asyncio
async def test_delete_rejects_self_and_admin_targets(session: AsyncSession) -> None:
    admin = await _create_arena_user(
        session, name="Admin", email="admin-guard@test.example", role=ArenaRole.ARENA_ADMIN
    )
    other_admin = await _create_arena_user(
        session, name="Other Admin", email="other-admin-guard@test.example", role=ArenaRole.ARENA_ADMIN
    )
    admin_id, other_admin_id = admin.id, other_admin.id
    with pytest.raises(AccountDeletionError, match="own account"):
        await delete_account(session, admin_id=admin.id, user_id=admin.id)
    with pytest.raises(AccountDeletionError, match="Demote"):
        await delete_account(session, admin_id=admin.id, user_id=other_admin.id)
    await session.rollback()
    assert await session.scalar(select(arena_users.c.id).where(arena_users.c.id == admin_id)) == admin_id
    assert await session.scalar(select(arena_users.c.id).where(arena_users.c.id == other_admin_id)) == other_admin_id


@pytest.mark.asyncio
async def test_missing_transfer_recipient_rolls_back_temporary_deactivation(session: AsyncSession) -> None:
    """A failed atomic deletion leaves an active account that can be retried."""
    admin = await _create_arena_user(
        session, name="Admin", email="admin-retry@test.example", role=ArenaRole.ARENA_ADMIN
    )
    target = await _create_arena_user(
        session, name="Only Judge", email="only-judge@test.example", role=ArenaRole.ARENA_JUDGE
    )
    admin_id, target_id = admin.id, target.id
    await session.execute(
        insert(arena_classes).values(
            id="00000000-0000-4000-8000-00000000d003",
            name="Class without replacement",
            teacher_id=target_id,
            starts_on=date(2026, 1, 1),
            finishes_on=date(2026, 12, 31),
        )
    )
    await session.commit()

    preview = await deletion_preview(session, target_id)
    assert preview.missing_recipients is True
    assert preview.teachers == ()
    with pytest.raises(AccountDeletionError, match="replacement class teacher"):
        await delete_account(session, admin_id=admin_id, user_id=target_id)
    await session.rollback()

    row = (await session.execute(select(arena_users.c.ativo).where(arena_users.c.id == target_id))).one()
    assert row.ativo is True
