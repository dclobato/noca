#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The real Arena lifecycle services against published similarity results.

Account deletion, problem purge and set deletion remove dependent rows through
foreign-key cascades, and the closure barrier is a row lock; the SQLite
fixtures enforce neither, so these run on PostgreSQL only. They live beside the
source tests to share their committed world.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

from arena.services import admin_problem_lifecycle_service as lifecycle
from arena.services import arena_problem_set_service as set_service
from arena.services.admin_user_deletion_service import delete_account
from arena.services.submission_service import ArenaSubmissionServiceError, _validate_problem_set_tie
from shared.db_schema.arena import (
    arena_problem_set_membership_snapshots,
    arena_problem_sets,
    arena_submissions,
    arena_username_reservations,
    arena_users,
)
from shared.enumerations import ArenaRole
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from similarity.arena_source import ArenaSimilaritySource
from tests.similarity.arena_source.world import World, analysis, pair

_BLOCK_PROBE_SECONDS = 0.75


class Published:
    """A closed set with two problems and three students, analysed and published."""

    def __init__(self) -> None:
        self.set_id = ""
        self.problems: list[str] = []
        self.users: list[str] = []


@pytest.fixture
async def published(pg_world: World, pg_source: ArenaSimilaritySource) -> Published:
    made = Published()
    made.problems = [await pg_world.problem(), await pg_world.problem()]
    made.users = [await pg_world.user() for _ in range(3)]
    made.set_id = await pg_world.open_set(made.problems)
    submissions = {
        (user, problem): await pg_world.submit(user, problem, made.set_id)
        for user in made.users
        for problem in made.problems
    }
    await pg_world.end(made.set_id)
    pending = await pg_world.pending(pg_source, made.set_id)
    assert pending is not None
    await pg_source.load(pending)
    pairs = [
        pair(
            pg_world,
            made.set_id,
            problem,
            (first, submissions[first, problem]),
            (second, submissions[second, problem]),
            0.75,
        )
        for problem in made.problems
        for index, first in enumerate(made.users)
        for second in made.users[index + 1 :]
    ]
    assert await pg_source.publish_result(pending, analysis(pairs)) is True
    assert len(await pg_world.pairs(made.set_id)) == 6
    return made


async def test_deleting_an_account_removes_its_pairs_and_nothing_else(pg_world: World, published: Published) -> None:
    admin = await pg_world.user(ArenaRole.ARENA_ADMIN, enrolled=False)
    gone = published.users[0]
    async with pg_world.engine.connect() as connection:
        username = await connection.scalar(select(arena_users.c.username).where(arena_users.c.id == gone))

    try:
        async with pg_world.session() as session:
            await delete_account(session, admin_id=admin, user_id=gone)
            await session.commit()
        pg_world.user_ids.remove(gone)

        pairs = await pg_world.pairs(published.set_id)
        assert len(pairs) == 2
        assert all(gone not in (row["user_low_id"], row["user_high_id"]) for row in pairs)
        run = await pg_world.run(published.set_id)
        assert run is not None and run["status"] == "completed"
        assert gone not in repr(run)
    finally:
        async with pg_world.session() as session:
            await session.execute(
                delete(arena_username_reservations).where(arena_username_reservations.c.username == username)
            )
            await session.commit()


async def test_purging_a_problem_removes_its_pairs_and_keeps_it_marked_unavailable(
    pg_world: World, published: Published, tmp_path: Path
) -> None:
    purged, kept = published.problems

    async with pg_world.session() as session:
        preview = await lifecycle.inspect_problem_impact(session, purged)
        await session.rollback()
        await lifecycle.prepare_admin_purge(
            session, purged, testcase_dir=tmp_path, expected_confirmation_token=preview.confirmation_token
        )
        await session.commit()
    pg_world.problem_ids.remove(purged)

    assert {row["problem_id"] for row in await pg_world.pairs(published.set_id)} == {kept}
    run = await pg_world.run(published.set_id)
    assert run is not None and run["status"] == "completed"
    async with pg_world.engine.connect() as connection:
        marker = dict(
            (
                await connection.execute(
                    select(
                        arena_problem_set_membership_snapshots.c.snapshot_problem_key,
                        arena_problem_set_membership_snapshots.c.problem_id,
                    ).where(arena_problem_set_membership_snapshots.c.problem_set_id == published.set_id)
                )
            ).all()
        )
    # Purged: still in the frozen composition, with no live problem and no pair.
    assert marker == {purged: None, kept: kept}


async def test_deleting_a_set_removes_its_run_and_pairs(pg_world: World, published: Published) -> None:
    async with pg_world.session() as session:
        await set_service.delete_problem_set(
            session, actor_id=pg_world.teacher_id, actor_role=ArenaRole.ARENA_JUDGE, set_id=published.set_id
        )
        await session.commit()

    assert await pg_world.run(published.set_id) is None
    assert await pg_world.pairs(published.set_id) == []


async def test_reopening_removes_the_run_and_pairs_with_the_snapshots(pg_world: World, published: Published) -> None:
    await pg_world.reopen(published.set_id)

    assert await pg_world.run(published.set_id) is None
    assert await pg_world.pairs(published.set_id) == []
    async with pg_world.engine.connect() as connection:
        generation = await connection.scalar(
            select(arena_problem_sets.c.closure_generation).where(arena_problem_sets.c.id == published.set_id)
        )
    assert generation == 1


async def test_a_tie_waiting_on_the_snapshot_is_refused_once_the_set_is_frozen(pg_world: World) -> None:
    """The delayed request comes from a student who had not submitted before."""
    problem = await pg_world.problem()
    newcomer = await pg_world.user()
    set_id = await pg_world.open_set([problem])
    closed_at = datetime.now(UTC) - timedelta(seconds=1)

    async with pg_world.session() as freezing:
        # "Stop now": the deadline and the freeze land together, under the set row lock.
        await freezing.execute(
            update(arena_problem_sets).where(arena_problem_sets.c.id == set_id).values(deadline=closed_at)
        )
        await snapshot_problem_set(freezing, set_id=set_id, now=closed_at)

        async with pg_world.session() as submitting:
            tie = asyncio.create_task(_validate_problem_set_tie(submitting, newcomer, problem, set_id))
            await asyncio.sleep(_BLOCK_PROBE_SECONDS)
            assert not tie.done(), "the tie was decided while the snapshot held the set row"

            await freezing.commit()

            with pytest.raises(ArenaSubmissionServiceError, match="not accepting"):
                await asyncio.wait_for(tie, timeout=10)
            await submitting.rollback()


async def test_a_tie_committed_before_the_freeze_is_part_of_the_analysis(
    pg_world: World, pg_source: ArenaSimilaritySource
) -> None:
    problem = await pg_world.problem()
    student = await pg_world.user()
    set_id = await pg_world.open_set([problem])
    submission = str(uuid.uuid4())

    async with pg_world.session() as submitting:
        # The accepted tie holds the set row until its submission commits.
        await _validate_problem_set_tie(submitting, student, problem, set_id)
        await submitting.execute(
            arena_submissions.insert().values(
                id=submission,
                user_id=student,
                problem_id=problem,
                language_id=pg_world.python,
                source_code="print(1)\n",
                source_hash="0" * 64,
                source_size_bytes=9,
                problem_set_id=set_id,
            )
        )
        freezing = asyncio.create_task(pg_world.end(set_id))
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not freezing.done(), "the set was frozen while a tie was still being written"

        await submitting.commit()
        await asyncio.wait_for(freezing, timeout=10)

    pending = await pg_world.pending(pg_source, set_id)
    assert pending is not None
    assert [record.submission_id for record in await pg_source.load(pending)] == [submission]
