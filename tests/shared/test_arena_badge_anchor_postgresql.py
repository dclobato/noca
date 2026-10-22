#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL coverage for the ``arena_user_badges.submission_id`` foreign key.

A badge names the submission that earned it or it does not exist: the column is
``NOT NULL`` and its foreign key is ``ON DELETE CASCADE``, so deleting a
submission deletes the badges that named it. SQLite does not enforce foreign-key
actions unless `PRAGMA foreign_keys` is on, which the suite's default session
does not set, so the cascade can only be observed against a real PostgreSQL
database.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import delete, exc, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from arena.config import settings
from arena.database import create_engine
from shared.db_schema import languages, metadata
from shared.db_schema.arena import (
    arena_notifications,
    arena_problems,
    arena_submission_judgments,
    arena_submissions,
    arena_user_badges,
    arena_users,
)
from shared.enumerations import ArenaBadge, ArenaNotificationKind, JudgmentStatus, ProblemValidatorType, Verdict
from shared.services.arena_badge_writer import apply_badge_awards
from tests.conftest import skip_unless_schema_at_head

_WHEN = datetime(2026, 6, 22, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def postgres_badge_session() -> AsyncIterator[AsyncSession]:
    """Yield a rolled-back session in a private PostgreSQL schema.

    Follows the suite's "try, then skip" contract: an unreachable server skips
    instead of failing, and CI supplies real ``NOCA_DB_*`` values. Full badge
    passes scan all users, so a rollback alone cannot isolate them from rows
    committed by parallel tests. The schema and its tables roll back together.
    """
    engine = create_engine(settings.db_url, poolclass=NullPool)
    # Never interpolate settings.db_url into output: it carries the password in
    # clear text, and skip reasons reach CI logs and JUnit artifacts.
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        try:
            transaction = await connection.begin()
            schema = f"badge_test_{uuid.uuid4().hex}"
            await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            await connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
            await connection.execution_options(schema_translate_map={None: schema})
            await connection.run_sync(metadata.create_all)
            # Runtime queries must still resolve the pass's temporary tables
            # through pg_temp, rather than qualifying them with our schema.
            await connection.execution_options(schema_translate_map=None)
            async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                yield session
            await transaction.rollback()
        finally:
            await connection.close()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgresql_badge_session_excludes_shared_users(postgres_badge_session: AsyncSession) -> None:
    """A full user scan ignores rows outside the test's private schema."""
    session = postgres_badge_session
    user_id = str(uuid.uuid4())
    # Seed the shared table in this same transaction: the connection can see
    # the row, but an unqualified badge query must not. Teardown rolls it back.
    await session.execute(
        text(
            "INSERT INTO public.arena_users (id, nome, username, email_normalizado, password_hash) "
            "VALUES (:id, 'Other worker', :username, :email, 'x')"
        ),
        {"id": user_id, "username": f"other-{user_id}", "email": f"{user_id}@test.example"},
    )
    assert await session.scalar(text("SELECT id FROM public.arena_users WHERE id = :id"), {"id": user_id}) == user_id
    assert user_id not in (await session.execute(select(arena_users.c.id))).scalars().all()


async def _seed_ac(session: AsyncSession) -> tuple[str, str]:
    """Insert a language, user, problem, and one Accepted submission.

    Everything is created inside the fixture's transaction and rolled back, so
    the real foreign keys are enforced without leaving rows behind.

    Returns:
        Tuple of (user id, submission id).
    """
    user_id = str(uuid.uuid4())
    await session.execute(
        arena_users.insert().values(
            id=user_id,
            nome="Anchor User",
            email_normalizado=f"{user_id}@test.example",
            password_hash="x",
        )
    )
    language_id = f"badge-anchor-{uuid.uuid4().hex[:8]}"
    await session.execute(
        languages.insert().values(
            id=language_id,
            name="Python 3.14",
            icon="python",
            compile_image="noca/judge-python3:compile",
            run_image="noca/judge-python3:run",
            compile_cmd=["python3", "-m", "py_compile", "/sandbox/source.py"],
            run_cmd=["python3", "-u", "/sandbox/source.py"],
            source_filename="source.py",
            artifact_path="/sandbox/source.py",
            artifact_is_source=True,
            compile_timeout_s=10.0,
        )
    )
    problem_id = str(uuid.uuid4())
    await session.execute(
        arena_problems.insert().values(
            id=problem_id,
            arena_number=int(uuid.uuid4().int % 1_000_000_000) + 1,
            title=f"Anchor Problem {uuid.uuid4().hex[:8]}",
            owner_id=user_id,
            problem_statement="<p>Echo.</p>",
            validator_type=ProblemValidatorType.STANDARD,
        )
    )
    submission_id = str(uuid.uuid4())
    await session.execute(
        arena_submissions.insert().values(
            id=submission_id,
            user_id=user_id,
            problem_id=problem_id,
            language_id=language_id,
            source_code="int main(){}",
            source_hash=submission_id,
            source_size_bytes=12,
            created_at=_WHEN,
        )
    )
    await session.execute(
        arena_submission_judgments.insert().values(
            id=str(uuid.uuid4()),
            submission_id=submission_id,
            status=JudgmentStatus.DONE.value,
            autojudge_verdict=Verdict.AC.value,
            final_verdict=Verdict.AC.value,
            finished_at=_WHEN,
            created_at=_WHEN,
        )
    )
    return user_id, submission_id


@pytest.mark.asyncio
async def test_deleting_the_awarding_submission_deletes_the_badge(
    postgres_badge_session: AsyncSession,
) -> None:
    """``ON DELETE CASCADE``: a badge cannot outlive the work it names."""
    session = postgres_badge_session
    user_id, submission_id = await _seed_ac(session)
    await apply_badge_awards(
        session,
        {(user_id, ArenaBadge.HELLO_WORLD): submission_id},
        full_reconcile=False,
    )
    await session.flush()

    await session.execute(
        delete(arena_submission_judgments).where(arena_submission_judgments.c.submission_id == submission_id)
    )
    await session.execute(delete(arena_submissions).where(arena_submissions.c.id == submission_id))
    await session.flush()

    rows = (
        await session.execute(select(arena_user_badges.c.badge).where(arena_user_badges.c.user_id == user_id))
    ).all()
    assert rows == []


@pytest.mark.asyncio
async def test_a_badge_without_an_awarding_submission_is_rejected(
    postgres_badge_session: AsyncSession,
) -> None:
    """The invariant is the database's, not the award code's."""
    session = postgres_badge_session
    user_id, _ = await _seed_ac(session)

    with pytest.raises(exc.IntegrityError):
        await session.execute(
            arena_user_badges.insert().values(
                id=str(uuid.uuid4()),
                user_id=user_id,
                badge=ArenaBadge.CLEAN_CODE.value,
                awarded_at=_WHEN,
                submission_id=None,
            )
        )


@pytest.mark.asyncio
async def test_postgresql_groups_returned_awards_into_one_notification(postgres_badge_session: AsyncSession) -> None:
    """PostgreSQL RETURNING produces one summary and silent repeat cycles."""
    session = postgres_badge_session
    user, submission = await _seed_ac(session)
    desired = {(user, ArenaBadge.HELLO_WORLD): submission, (user, ArenaBadge.ONE_SHOT): submission}
    counts = await apply_badge_awards(session, desired, full_reconcile=False)
    assert counts.inserted == 2
    rows = (
        (
            await session.execute(
                select(arena_notifications).where(
                    arena_notifications.c.user_id == user,
                    arena_notifications.c.notification_kind == ArenaNotificationKind.BADGE_AWARDED.value,
                )
            )
        )
        .mappings()
        .all()
    )
    assert len(rows) == 1
    assert rows[0]["context"] == {"badges": ["helloworld", "oneshot"]}
    assert "You earned 2 badges:" in rows[0]["message"]
    assert (await apply_badge_awards(session, desired, full_reconcile=False)).inserted == 0
