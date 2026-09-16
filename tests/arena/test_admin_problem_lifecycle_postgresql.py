#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proof that an assignment cannot slip past a concurrent retirement.

``retire_problem`` and ``add_problems_to_set`` both reach the problem row under
``SELECT ... FOR UPDATE``, which is what stops a teacher from assigning a problem
in the instant its author retires it. Without the lock both transactions would
read ``retired_at IS NULL``, and the set would end up holding a problem that no
longer accepts new assignments -- exactly the dead assignment link issue #238
describes.

SQLite renders no ``FOR UPDATE`` and serialises the test transport, so this runs
against a real database from two independent connections, following the "try,
then skip" contract of ``test_parental_consent_grant_postgresql.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

import arena.models.arena_classes  # noqa: F401
import arena.models.arena_problem_sets  # noqa: F401
import arena.models.arena_problems  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.config import settings
from arena.database import create_engine
from arena.models.arena_classes import ArenaClass
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services import admin_problem_lifecycle_service as lifecycle
from arena.services import arena_problem_set_service as set_service
from shared.db_schema.arena import arena_problem_set_problems
from shared.enumerations import ArenaRole, ProblemValidatorType
from tests.conftest import skip_unless_schema_at_head

_TEACHER_ID = "00000000-0000-4000-8000-0000000b1f00"
_PROBLEM_ID = "00000000-0000-4000-8000-0000000b1f01"
_CLASS_ID = "00000000-0000-4000-8000-0000000b1f02"
_SET_ID = "00000000-0000-4000-8000-0000000b1f03"
_ARENA_NUMBER = 987_654_321
_BLOCK_PROBE_SECONDS = 0.75


@pytest_asyncio.fixture
async def postgres_engine() -> AsyncIterator[AsyncEngine]:
    """Yield an engine bound to a real PostgreSQL database, or skip."""
    engine = create_engine(settings.db_url, poolclass=NullPool)
    # Never interpolate settings.db_url into output: it carries the password in
    # clear text, and skip reasons reach CI logs and JUnit artifacts.
    safe_url = engine.url.render_as_string(hide_password=True)
    try:
        try:
            connection = await engine.connect()
        except Exception as exc:  # noqa: BLE001 -- drivers raise their own unwrapped errors
            pytest.skip(f"PostgreSQL at {safe_url} is unavailable for tests: {exc}")
        await skip_unless_schema_at_head(connection, safe_url)
        await connection.close()
        yield engine
    finally:
        await engine.dispose()


async def _seed(engine: AsyncEngine) -> None:
    """Commit one published problem and one empty, accepting set to assign it to."""
    today = date.today()
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        teacher = ArenaUser(
            nome="Concurrency Teacher",
            email_normalizado="concurrency-lifecycle-teacher@test.example",
            password_hash="x",
            role=ArenaRole.ARENA_JUDGE,
            can_edit=True,
            ativo=True,
            email_confirmado=True,
            dta_nascimento=date(1990, 1, 1),
            consentimento_responsavel=True,
            session_version=0,
        )
        teacher.id = _TEACHER_ID
        problem = ArenaProblem(
            arena_number=_ARENA_NUMBER,
            title="Concurrency Problem",
            owner_id=_TEACHER_ID,
            enabled=True,
            problem_statement="<p>Echo.</p>",
            validator_type=ProblemValidatorType.STANDARD,
        )
        problem.id = _PROBLEM_ID
        arena_class = ArenaClass(
            name="Concurrency Class",
            teacher_id=_TEACHER_ID,
            starts_on=today - timedelta(days=10),
            finishes_on=today + timedelta(days=30),
        )
        arena_class.id = _CLASS_ID
        problem_set = ArenaProblemSet(
            class_id=_CLASS_ID,
            name="Concurrency Set",
            starts_on=datetime.now(UTC) + timedelta(hours=1),
            deadline=datetime.now(UTC) + timedelta(days=7),
        )
        problem_set.id = _SET_ID
        session.add_all([teacher, problem, arena_class, problem_set])
        await session.commit()


async def _cleanup(engine: AsyncEngine) -> None:
    """Remove every seeded row, children first."""
    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        await session.execute(
            delete(arena_problem_set_problems).where(arena_problem_set_problems.c.problem_set_id == _SET_ID)
        )
        await session.execute(delete(ArenaProblemSet).where(ArenaProblemSet.id == _SET_ID))
        await session.execute(delete(ArenaClass).where(ArenaClass.id == _CLASS_ID))
        await session.execute(delete(ArenaProblem).where(ArenaProblem.id == _PROBLEM_ID))
        await session.execute(delete(ArenaUser).where(ArenaUser.id == _TEACHER_ID))
        await session.commit()


@pytest.mark.asyncio
async def test_an_assignment_racing_a_retirement_blocks_then_is_refused(
    postgres_engine: AsyncEngine,
) -> None:
    await _cleanup(postgres_engine)
    await _seed(postgres_engine)

    try:
        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as retiring:
            # Writer A retires the problem and holds its row lock, uncommitted.
            await lifecycle.retire_problem(retiring, _PROBLEM_ID)

            async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as assigning:
                # Writer B assigns the same problem. It must not read the row while
                # A holds it, or it would see a published problem and assign it.
                pending = asyncio.create_task(
                    set_service.add_problems_to_set(
                        assigning,
                        actor_id=_TEACHER_ID,
                        actor_role=ArenaRole.ARENA_JUDGE,
                        set_id=_SET_ID,
                        refs=[_PROBLEM_ID],
                        now=datetime.now(UTC),
                    )
                )
                await asyncio.sleep(_BLOCK_PROBE_SECONDS)
                assert not pending.done(), "the assignment read the problem while retirement held its row lock"

                await retiring.commit()

                with pytest.raises(set_service.ArenaProblemSetValidationError, match="enabled, non-retired"):
                    await asyncio.wait_for(pending, timeout=10)
                await assigning.rollback()

        async with AsyncSession(bind=postgres_engine, expire_on_commit=False) as check:
            problem = (await check.execute(select(ArenaProblem).where(ArenaProblem.id == _PROBLEM_ID))).scalar_one()
            assert problem.retired_at is not None
            assert problem.enabled is False
            members = (
                await check.execute(
                    select(arena_problem_set_problems.c.problem_id).where(
                        arena_problem_set_problems.c.problem_set_id == _SET_ID
                    )
                )
            ).all()
            assert members == [], "the retired problem must not have landed in the set"
    finally:
        await _cleanup(postgres_engine)
