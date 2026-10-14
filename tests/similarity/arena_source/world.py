#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A small committed Arena world for the similarity source tests.

Every helper commits, because the source opens its own connections. On
PostgreSQL the database is shared with other tests and with development data,
so each world uses random identifiers, never assumes it is alone, and removes
what it created.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import arena.models.arena_classes  # noqa: F401
import arena.models.arena_problem_set_snapshots  # noqa: F401
import arena.models.arena_problem_sets  # noqa: F401
import arena.models.arena_problems  # noqa: F401
import arena.models.arena_submissions  # noqa: F401
import arena.models.arena_users  # noqa: F401
from arena.models.arena_classes import ArenaClass, ArenaClassMembership
from arena.models.arena_problem_sets import ArenaProblemSet
from arena.models.arena_problems import ArenaProblem
from arena.models.arena_users import ArenaUser
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from shared.db_schema.arena import (
    arena_classes,
    arena_problem_set_membership_snapshots,
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problems,
    arena_similarity_pairs,
    arena_similarity_runs,
    arena_submissions,
    arena_users,
)
from shared.db_schema.language import languages
from shared.enumerations import ArenaClassMembershipStatus, ArenaRole, ProblemValidatorType
from shared.services.arena_account_lifecycle import lock_arena_derived_data
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from similarity.arena_source import ArenaSimilaritySource
from similarity.engine import ENGINE_ADAPTER_VERSION, AnalysisResult, EngineInfo, PairScore
from similarity.sources import PendingGrouper
from web.models.language import Language

ENGINE_INFO = EngineInfo(
    dolos_version="2.9.3", adapter_version=ENGINE_ADAPTER_VERSION, parameters={"kgramLength": "23"}
)


def analysis(
    pairs: list[PairScore] | None = None,
    *,
    unsupported: tuple[str, ...] = (),
    uncomparable: tuple[str, ...] = (),
) -> AnalysisResult:
    """Build a controlled engine result."""
    return AnalysisResult(
        pairs=tuple(pairs or ()),
        uncomparable_submission_ids=uncomparable,
        unsupported_submission_ids=unsupported,
        engine=ENGINE_INFO,
    )


class World:
    """Committed Arena rows owned by one test."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.user_ids: list[str] = []
        self.problem_ids: list[str] = []
        self.class_ids: list[str] = []
        self.language_ids: list[str] = []
        self.teacher_id = ""
        self.class_id = ""
        self.python = ""
        self.java = ""

    def session(self) -> AsyncSession:
        """Open a session on the world's database."""
        return AsyncSession(bind=self.engine, expire_on_commit=False)

    async def user(self, role: ArenaRole = ArenaRole.ARENA_USER, *, enrolled: bool = True) -> str:
        """Create a user, enrolled in the world's class unless told otherwise."""
        async with self.session() as session:
            user = ArenaUser(
                nome=f"Similarity {uuid.uuid4().hex[:6]}",
                email_normalizado=f"similarity-{uuid.uuid4().hex[:10]}@test.example.com",
                dta_nascimento=date(1998, 1, 1),
                role=role,
            )
            user.password = "Senha@Forte1!"
            user.ativo = True
            session.add(user)
            await session.flush()
            if enrolled and self.class_id:
                session.add(
                    ArenaClassMembership(
                        class_id=self.class_id,
                        user_id=user.id,
                        event_date=date.today() - timedelta(days=5),
                        status=ArenaClassMembershipStatus.ACTIVE.value,
                    )
                )
            await session.commit()
            self.user_ids.append(user.id)
            return user.id

    async def start(self) -> None:
        """Create the teacher, the class and two languages the tests treat as supported.

        The languages get random ids so parallel tests never share a row; the
        fixtures make the source's validation accept them as supported.
        """
        self.python = await self.language()
        self.java = await self.language()
        self.teacher_id = await self.user(ArenaRole.ARENA_JUDGE, enrolled=False)
        async with self.session() as session:
            arena_class = ArenaClass(
                name=f"Similarity {uuid.uuid4().hex[:6]}",
                teacher_id=self.teacher_id,
                starts_on=date.today() - timedelta(days=30),
                finishes_on=date.today() + timedelta(days=30),
            )
            session.add(arena_class)
            await session.commit()
            self.class_id = arena_class.id
            self.class_ids.append(arena_class.id)

    async def problem(self) -> str:
        """Create a published problem owned by the teacher."""
        async with self.session() as session:
            problem = ArenaProblem(
                arena_number=int(uuid.uuid4().int % 900_000_000) + 100_000_000,
                title=f"Similarity {uuid.uuid4().hex[:8]}",
                owner_id=self.teacher_id,
                enabled=True,
                problem_statement="<p>Echo.</p>",
                validator_type=ProblemValidatorType.STANDARD,
            )
            session.add(problem)
            await session.commit()
            self.problem_ids.append(problem.id)
            return problem.id

    async def language(self) -> str:
        """Create a language row with a random id."""
        async with self.session() as session:
            language = Language(
                id=f"similarity-test-{uuid.uuid4().hex[:8]}",
                name="Similarity Test Language",
                icon="test",
                compile_image="noca/test:compile",
                run_image="noca/test:run",
                compile_cmd=["true"],
                run_cmd=["true"],
                source_filename="main.txt",
                artifact_path="/sandbox/main.txt",
                artifact_is_source=True,
                compile_timeout_s=10.0,
                active=True,
            )
            session.add(language)
            await session.commit()
            self.language_ids.append(language.id)
            return language.id

    async def open_set(self, problems: list[str], *, deadline: datetime | None = None) -> str:
        """Create a set that accepts submissions and holds the given problems."""
        now = datetime.now(UTC)
        async with self.session() as session:
            problem_set = ArenaProblemSet(
                class_id=self.class_id,
                name=f"Set {uuid.uuid4().hex[:6]}",
                starts_on=now - timedelta(days=2),
                deadline=deadline or now + timedelta(days=1),
            )
            session.add(problem_set)
            await session.flush()
            for problem_id in problems:
                await session.execute(
                    arena_problem_set_problems.insert().values(problem_set_id=problem_set.id, problem_id=problem_id)
                )
            await session.commit()
            return problem_set.id

    async def submit(
        self,
        user_id: str,
        problem_id: str,
        set_id: str | None,
        *,
        language: str | None = None,
        code: str = "print(1)\n",
    ) -> str:
        """Insert one submission directly, bypassing acceptance rules."""
        language = language or self.python
        submission_id = str(uuid.uuid4())
        data = code.encode()
        async with self.session() as session:
            await session.execute(
                arena_submissions.insert().values(
                    id=submission_id,
                    user_id=user_id,
                    problem_id=problem_id,
                    language_id=language,
                    source_code=code,
                    source_hash=hashlib.sha256(data).hexdigest(),
                    source_size_bytes=len(data),
                    problem_set_id=set_id,
                )
            )
            await session.commit()
        return submission_id

    async def end(self, set_id: str, *, deadline: datetime | None = None, snapshot: bool = True) -> datetime:
        """Move a set's deadline into the past and, by default, snapshot it."""
        closed_at = deadline or datetime.now(UTC) - timedelta(hours=1)
        async with self.session() as session:
            await session.execute(
                update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(deadline=closed_at)
            )
            if snapshot:
                await snapshot_problem_set(session, set_id=set_id, now=closed_at)
            await session.commit()
        return closed_at

    async def closed_set(self, problems: list[str], *, deadline: datetime | None = None) -> str:
        """Create a set that is already closed and snapshotted."""
        set_id = await self.open_set(problems)
        await self.end(set_id, deadline=deadline)
        return set_id

    async def reopen(self, set_id: str) -> None:
        """Reopen a closed set through the administrator service."""
        now = datetime.now(UTC)
        async with self.session() as session:
            await reopen_problem_set(
                session,
                actor_id=self.teacher_id,
                actor_role=ArenaRole.ARENA_ADMIN,
                set_id=set_id,
                new_deadline=now + timedelta(days=1),
                now=now,
            )
            await session.commit()

    async def purge_problem(self, session: AsyncSession, problem_id: str) -> None:
        """Apply the database effects of the administrator purge, without committing.

        The same statements, in the same order and under the same lock, as
        ``prepare_admin_purge``; the real service is exercised in ``tests/arena``.
        """
        await lock_arena_derived_data(session)
        await session.execute(delete(arena_submissions).where(arena_submissions.c.problem_id == problem_id))
        await session.execute(
            update(arena_problem_set_membership_snapshots)
            .where(arena_problem_set_membership_snapshots.c.problem_id == problem_id)
            .values(problem_id=None)
        )
        await session.execute(
            delete(arena_problem_set_problems).where(arena_problem_set_problems.c.problem_id == problem_id)
        )
        await session.execute(delete(arena_problems).where(arena_problems.c.id == problem_id))

    async def delete_user(self, session: AsyncSession, user_id: str) -> None:
        """Apply the database effects of account deletion, without committing.

        The lock and the two deletes ``delete_account`` ends with; the real
        service is exercised in ``tests/arena``.
        """
        await lock_arena_derived_data(session)
        await session.execute(delete(arena_submissions).where(arena_submissions.c.user_id == user_id))
        await session.execute(delete(arena_users).where(arena_users.c.id == user_id))

    async def pending(self, source: ArenaSimilaritySource, set_id: str) -> PendingGrouper | None:
        """Select pending work and return this set's entry, if it is due."""
        for item in await source.select_pending(1_000_000):
            if item.grouper_id == set_id:
                return item
        return None

    async def run(self, set_id: str) -> dict[str, object] | None:
        """Return the set's run row, if any."""
        async with self.engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(arena_similarity_runs).where(arena_similarity_runs.c.problem_set_id == set_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row is not None else None

    async def pairs(self, set_id: str) -> list[dict[str, object]]:
        """Return the set's pair rows in key order."""
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                select(arena_similarity_pairs)
                .where(arena_similarity_pairs.c.problem_set_id == set_id)
                .order_by(
                    arena_similarity_pairs.c.problem_id,
                    arena_similarity_pairs.c.user_low_id,
                    arena_similarity_pairs.c.user_high_id,
                )
            )
            return [dict(row) for row in rows.mappings()]

    async def cleanup(self) -> None:
        """Remove everything this world created, children first."""
        async with self.session() as session:
            if self.user_ids:
                await session.execute(delete(arena_submissions).where(arena_submissions.c.user_id.in_(self.user_ids)))
            if self.problem_ids:
                await session.execute(
                    delete(arena_submissions).where(arena_submissions.c.problem_id.in_(self.problem_ids))
                )
            if self.class_ids:
                await session.execute(
                    delete(arena_problem_sets).where(arena_problem_sets.c.class_id.in_(self.class_ids))
                )
                await session.execute(delete(arena_classes).where(arena_classes.c.id.in_(self.class_ids)))
            if self.problem_ids:
                await session.execute(delete(arena_problems).where(arena_problems.c.id.in_(self.problem_ids)))
            if self.user_ids:
                await session.execute(delete(arena_users).where(arena_users.c.id.in_(self.user_ids)))
            if self.language_ids:
                await session.execute(delete(languages).where(languages.c.id.in_(self.language_ids)))
            await session.commit()


def pair(
    world: World,
    set_id: str,
    problem_id: str,
    first: tuple[str, str],
    second: tuple[str, str],
    score: float,
    *,
    language: str | None = None,
) -> PairScore:
    """Build a canonical pair from two ``(user_id, submission_id)`` witnesses."""
    low, high = sorted((first, second))
    return PairScore(
        grouper_id=set_id,
        problem_id=problem_id,
        participant_low=low[0],
        participant_high=high[0],
        score=score,
        submission_low=low[1],
        submission_high=high[1],
        language_id=language or world.python,
    )


def ordered(first: str, second: str) -> tuple[str, str]:
    """Return two identifiers in the engine's canonical order."""
    return (first, second) if first < second else (second, first)
