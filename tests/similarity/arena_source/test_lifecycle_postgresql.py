#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""PostgreSQL proof that a lifecycle operation and an analysis cannot cross.

The analysis runs outside any transaction, so the set can be reopened, closed
again or deleted, and an account or a problem can vanish, between the load and
the publication, or while the publication waits for a lock. Each case must end
with either the whole current result or nothing, and never an orphan row.

SQLite has no advisory lock, no ``FOR UPDATE`` and (in these fixtures) no
enforced foreign keys, so everything here needs a real database and two
independent connections.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from arena.services import arena_problem_set_service as set_service
from arena.services.arena_problem_set_reopen_service import reopen_problem_set
from shared.db_schema.arena import (
    arena_problem_set_problems,
    arena_problem_sets,
    arena_problems,
    arena_similarity_pairs,
    arena_similarity_runs,
    arena_users,
)
from shared.enumerations import ArenaRole
from shared.services.arena_account_lifecycle import lock_arena_derived_data
from shared.services.arena_problem_set_snapshots import snapshot_problem_set
from similarity.arena_source import ArenaSimilaritySource, closure_identity
from similarity.arena_source import source as source_module
from similarity.engine import AnalysisResult, DolosProcessError
from similarity.sources import PendingGrouper
from tests.similarity.arena_source.world import World, analysis, pair

_BLOCK_PROBE_SECONDS = 0.75
Operation = Callable[[AsyncSession], Awaitable[None]]


class Scene:
    """One closed set: two problems, three students, one submission each per problem."""

    def __init__(self) -> None:
        self.set_id = ""
        self.problems: list[str] = []
        self.users: list[str] = []
        self.submissions: dict[tuple[str, str], str] = {}

    def result(
        self, world: World, *, problems: list[str] | None = None, users: list[str] | None = None
    ) -> AnalysisResult:
        """Build a full result over the given problems and users."""
        chosen_users = users if users is not None else self.users
        pairs = []
        for problem in problems if problems is not None else self.problems:
            for index, first in enumerate(chosen_users):
                for second in chosen_users[index + 1 :]:
                    pairs.append(
                        pair(
                            world,
                            self.set_id,
                            problem,
                            (first, self.submissions[first, problem]),
                            (second, self.submissions[second, problem]),
                            0.5,
                        )
                    )
        return analysis(pairs)


@pytest.fixture
async def scene(pg_world: World) -> Scene:
    made = Scene()
    made.problems = [await pg_world.problem(), await pg_world.problem()]
    made.users = [await pg_world.user() for _ in range(3)]
    made.set_id = await pg_world.open_set(made.problems)
    for user in made.users:
        for problem in made.problems:
            made.submissions[user, problem] = await pg_world.submit(user, problem, made.set_id)
    await pg_world.end(made.set_id)
    return made


async def _loaded(world: World, source: ArenaSimilaritySource, set_id: str) -> PendingGrouper:
    pending = await world.pending(source, set_id)
    assert pending is not None
    await source.load(pending)
    return pending


async def _orphans(world: World) -> int:
    """Count pair rows whose run, users, problem or witnesses no longer exist."""
    async with world.engine.connect() as connection:
        return int(
            await connection.scalar(
                text(
                    "SELECT count(*) FROM arena_similarity_pairs p WHERE "
                    "NOT EXISTS (SELECT 1 FROM arena_similarity_runs r WHERE r.problem_set_id = p.problem_set_id) "
                    "OR NOT EXISTS (SELECT 1 FROM arena_users u WHERE u.id = p.user_low_id) "
                    "OR NOT EXISTS (SELECT 1 FROM arena_users u WHERE u.id = p.user_high_id) "
                    "OR NOT EXISTS (SELECT 1 FROM arena_problems q WHERE q.id = p.problem_id) "
                    "OR NOT EXISTS (SELECT 1 FROM arena_submissions s WHERE s.id = p.submission_low_id) "
                    "OR NOT EXISTS (SELECT 1 FROM arena_submissions s WHERE s.id = p.submission_high_id)"
                )
            )
            or 0
        )


async def _blocked_until_commit(world: World, operation: Operation, waiting: Callable[[], Awaitable[bool]]) -> bool:
    """Run ``operation`` uncommitted, start ``waiting``, prove it waits, then commit."""
    async with world.session() as session:
        await operation(session)
        task = asyncio.create_task(waiting())
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not task.done(), "the publication did not wait for the lifecycle operation"
        await session.commit()
        return await asyncio.wait_for(task, timeout=15)


def _reopen(world: World, set_id: str) -> Operation:
    async def operation(session: AsyncSession) -> None:
        now = datetime.now(UTC)
        await reopen_problem_set(
            session,
            actor_id=world.teacher_id,
            actor_role=ArenaRole.ARENA_ADMIN,
            set_id=set_id,
            new_deadline=now + timedelta(days=1),
            now=now,
        )

    return operation


def _delete_user(world: World, user_id: str) -> Operation:
    async def operation(session: AsyncSession) -> None:
        await world.delete_user(session, user_id)

    return operation


def _purge(world: World, problem_id: str) -> Operation:
    async def operation(session: AsyncSession) -> None:
        await world.purge_problem(session, problem_id)

    return operation


def _delete_set(world: World, set_id: str) -> Operation:
    async def operation(session: AsyncSession) -> None:
        await set_service.delete_problem_set(
            session, actor_id=world.teacher_id, actor_role=ArenaRole.ARENA_JUDGE, set_id=set_id
        )

    return operation


async def _apply(world: World, operation: Operation) -> None:
    async with world.session() as session:
        await operation(session)
        await session.commit()


async def test_reopening_during_the_analysis_discards_result_and_failure(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    for publish in ("result", "failure"):
        pending = await _loaded(pg_world, pg_source, scene.set_id)
        await pg_world.reopen(scene.set_id)

        if publish == "result":
            assert await pg_source.publish_result(pending, scene.result(pg_world)) is False
        else:
            assert await pg_source.publish_failure(pending, DolosProcessError("status 1")) is False

        assert await pg_world.run(scene.set_id) is None
        assert await pg_world.pairs(scene.set_id) == []
        await pg_world.end(scene.set_id)
    assert await _orphans(pg_world) == 0


async def test_a_result_of_the_previous_closure_is_rejected_after_reopen_and_reclose(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    old = await _loaded(pg_world, pg_source, scene.set_id)
    await pg_world.reopen(scene.set_id)
    await pg_world.end(scene.set_id)

    assert await pg_source.publish_result(old, scene.result(pg_world)) is False
    assert await pg_world.run(scene.set_id) is None

    old_failure = await _loaded(pg_world, pg_source, scene.set_id)
    await pg_world.reopen(scene.set_id)
    await pg_world.end(scene.set_id)
    assert await pg_source.publish_failure(old_failure, DolosProcessError("status 1")) is False
    assert await pg_world.run(scene.set_id) is None

    current = await _loaded(pg_world, pg_source, scene.set_id)
    assert closure_identity(current.generation) != closure_identity(old.generation)
    assert await pg_source.publish_result(current, scene.result(pg_world)) is True
    assert len(await pg_world.pairs(scene.set_id)) == 6
    assert await _orphans(pg_world) == 0


async def test_an_empty_set_reclosed_at_the_same_instant_is_still_a_new_closure(
    pg_world: World, pg_source: ArenaSimilaritySource
) -> None:
    set_id = await pg_world.closed_set([])
    old = await _loaded(pg_world, pg_source, set_id)
    async with pg_world.engine.connect() as connection:
        frozen_at = await connection.scalar(
            select(arena_problem_sets.c.membership_frozen_at).where(arena_problem_sets.c.id == set_id)
        )

    await pg_world.reopen(set_id)
    await pg_world.end(set_id, deadline=frozen_at)

    async with pg_world.engine.connect() as connection:
        row = (
            await connection.execute(
                select(arena_problem_sets.c.membership_frozen_at, arena_problem_sets.c.closure_generation).where(
                    arena_problem_sets.c.id == set_id
                )
            )
        ).one()
    assert (row.membership_frozen_at, row.closure_generation) == (frozen_at, 1)
    assert await pg_source.publish_result(old, analysis()) is False
    assert await pg_world.run(set_id) is None
    current = await _loaded(pg_world, pg_source, set_id)
    assert closure_identity(current.generation) != closure_identity(old.generation)
    assert await pg_source.publish_result(current, analysis()) is True


async def test_an_account_deleted_during_the_analysis_discards_it_and_the_next_one_excludes_the_account(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    gone = scene.users[0]
    for publish in ("result", "failure"):
        pending = await _loaded(pg_world, pg_source, scene.set_id)
        if publish == "result":
            await _apply(pg_world, _delete_user(pg_world, gone))
            pg_world.user_ids.remove(gone)
            assert await pg_source.publish_result(pending, scene.result(pg_world)) is False
        else:
            # The origins changed again: a failure of the older load says nothing now.
            gone_too = scene.users[1]
            await _apply(pg_world, _delete_user(pg_world, gone_too))
            pg_world.user_ids.remove(gone_too)
            assert await pg_source.publish_failure(pending, DolosProcessError("status 1")) is False
        assert await pg_world.run(scene.set_id) is None

    retry = await pg_world.pending(pg_source, scene.set_id)
    assert retry is not None
    records = await pg_source.load(retry)
    assert {record.participant_id for record in records} == {scene.users[2]}
    assert await pg_source.publish_result(retry, analysis()) is True
    assert await _orphans(pg_world) == 0


async def test_a_problem_purged_during_the_analysis_discards_it_and_the_next_one_excludes_the_problem(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    purged, kept = scene.problems
    pending = await _loaded(pg_world, pg_source, scene.set_id)

    await _apply(pg_world, _purge(pg_world, purged))
    pg_world.problem_ids.remove(purged)

    assert await pg_source.publish_result(pending, scene.result(pg_world)) is False
    assert await pg_world.run(scene.set_id) is None

    retry = await pg_world.pending(pg_source, scene.set_id)
    assert retry is not None
    assert {record.problem_id for record in await pg_source.load(retry)} == {kept}
    assert await pg_source.publish_result(retry, scene.result(pg_world, problems=[kept])) is True
    assert {row["problem_id"] for row in await pg_world.pairs(scene.set_id)} == {kept}
    assert await _orphans(pg_world) == 0


async def test_a_set_deleted_during_the_analysis_stores_nothing(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(pg_world, pg_source, scene.set_id)

    await _apply(pg_world, _delete_set(pg_world, scene.set_id))

    assert await pg_source.publish_result(pending, scene.result(pg_world)) is False
    assert await pg_world.run(scene.set_id) is None
    assert await pg_world.pairs(scene.set_id) == []
    # Selected again after the deletion: the set no longer exists, so nothing loads.
    assert await pg_world.pending(pg_source, scene.set_id) is None
    assert await _orphans(pg_world) == 0


@pytest.mark.parametrize("operation_name", ["reopen", "delete_user", "purge", "delete_set"])
async def test_publication_waits_for_a_lifecycle_operation_in_flight_and_then_stores_nothing(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene, operation_name: str
) -> None:
    operation = {
        "reopen": _reopen(pg_world, scene.set_id),
        "delete_user": _delete_user(pg_world, scene.users[0]),
        "purge": _purge(pg_world, scene.problems[0]),
        "delete_set": _delete_set(pg_world, scene.set_id),
    }[operation_name]
    pending = await _loaded(pg_world, pg_source, scene.set_id)

    stored = await _blocked_until_commit(
        pg_world, operation, lambda: pg_source.publish_result(pending, scene.result(pg_world))
    )

    if operation_name == "delete_user":
        pg_world.user_ids.remove(scene.users[0])
    if operation_name == "purge":
        pg_world.problem_ids.remove(scene.problems[0])
    assert stored is False
    assert await pg_world.run(scene.set_id) is None
    assert await pg_world.pairs(scene.set_id) == []
    assert await _orphans(pg_world) == 0


@pytest.mark.parametrize("operation_name", ["reopen", "delete_user", "purge", "delete_set"])
async def test_a_lifecycle_operation_waits_for_a_publication_in_flight_and_then_removes_its_rows(
    pg_world: World,
    pg_source: ArenaSimilaritySource,
    scene: Scene,
    operation_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = {
        "reopen": _reopen(pg_world, scene.set_id),
        "delete_user": _delete_user(pg_world, scene.users[0]),
        "purge": _purge(pg_world, scene.problems[0]),
        "delete_set": _delete_set(pg_world, scene.set_id),
    }[operation_name]
    pending = await _loaded(pg_world, pg_source, scene.set_id)
    written, release = asyncio.Event(), asyncio.Event()
    # Pause the publication after its last statement, just before its commit.
    real_publish = source_module.publish_completed

    async def publish_then_pause(*args: object, **kwargs: object) -> bool:
        stored = await real_publish(*args, **kwargs)  # type: ignore[arg-type]
        written.set()
        await release.wait()
        return stored

    monkeypatch.setattr(source_module, "publish_completed", publish_then_pause)
    publishing = asyncio.create_task(pg_source.publish_result(pending, scene.result(pg_world)))
    await asyncio.wait_for(written.wait(), timeout=15)

    async with pg_world.session() as session:
        lifecycle = asyncio.create_task(operation(session))
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not lifecycle.done(), "the lifecycle operation did not wait for the publication"
        release.set()
        assert await asyncio.wait_for(publishing, timeout=15) is True
        await asyncio.wait_for(lifecycle, timeout=15)
        await session.commit()

    pairs = await pg_world.pairs(scene.set_id)
    if operation_name in ("reopen", "delete_set"):
        assert await pg_world.run(scene.set_id) is None
        assert pairs == []
    elif operation_name == "delete_user":
        pg_world.user_ids.remove(scene.users[0])
        assert len(pairs) == 2
        assert all(scene.users[0] not in (row["user_low_id"], row["user_high_id"]) for row in pairs)
    else:
        pg_world.problem_ids.remove(scene.problems[0])
        assert {row["problem_id"] for row in pairs} == {scene.problems[1]}
    assert await _orphans(pg_world) == 0


async def test_rewriting_a_sets_history_removes_its_run(pg_world: World, pg_source: ArenaSimilaritySource) -> None:
    problem = await pg_world.problem()
    set_id = await pg_world.closed_set([])
    pending = await _loaded(pg_world, pg_source, set_id)
    assert await pg_source.publish_result(pending, analysis()) is True

    # A frozen set with live membership and no history is what the writer rewrites.
    async with pg_world.session() as session:
        await session.execute(arena_problem_set_problems.insert().values(problem_set_id=set_id, problem_id=problem))
        await snapshot_problem_set(session, set_id=set_id, now=datetime.now(UTC) - timedelta(minutes=30))
        await session.commit()

    assert await pg_world.run(set_id) is None
    assert await pg_world.pending(pg_source, set_id) is not None


async def test_publication_takes_the_derived_data_lock_and_keeps_none_afterwards(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(pg_world, pg_source, scene.set_id)

    async def hold_lock(session: AsyncSession) -> None:
        await lock_arena_derived_data(session)

    # Loading and the analysis hold nothing: the lock is free to take right now.
    stored = await _blocked_until_commit(
        pg_world, hold_lock, lambda: pg_source.publish_result(pending, scene.result(pg_world))
    )

    assert stored is True
    async with pg_world.session() as session:
        await asyncio.wait_for(lock_arena_derived_data(session), timeout=5)
        await asyncio.wait_for(
            session.execute(
                select(arena_problem_sets.c.id).where(arena_problem_sets.c.id == scene.set_id).with_for_update()
            ),
            timeout=5,
        )
        await session.rollback()


@pytest.mark.parametrize("held", ["problem", "problem and user"])
async def test_publication_does_not_deadlock_with_a_submission_request(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene, held: str
) -> None:
    """Submission creation locks problem, then user, then set, without the derived lock."""
    pending = await _loaded(pg_world, pg_source, scene.set_id)

    async with pg_world.session() as request:
        await request.execute(
            select(arena_problems.c.id).where(arena_problems.c.id == scene.problems[0]).with_for_update()
        )
        if held == "problem and user":
            await request.execute(select(arena_users.c.id).where(arena_users.c.id == scene.users[0]).with_for_update())
        publishing = asyncio.create_task(pg_source.publish_result(pending, scene.result(pg_world)))
        await asyncio.sleep(_BLOCK_PROBE_SECONDS)
        assert not publishing.done(), "the publication did not wait for the problem lock"

        # The request goes on to its remaining locks; none is held by the publication.
        await asyncio.wait_for(
            request.execute(select(arena_users.c.id).where(arena_users.c.id == scene.users[0]).with_for_update()),
            timeout=5,
        )
        await asyncio.wait_for(
            request.execute(
                select(arena_problem_sets.c.id).where(arena_problem_sets.c.id == scene.set_id).with_for_update()
            ),
            timeout=5,
        )
        await request.commit()

    assert await asyncio.wait_for(publishing, timeout=15) is True
    assert len(await pg_world.pairs(scene.set_id)) == 6
    assert await _orphans(pg_world) == 0


async def test_the_database_itself_rejects_a_reversed_pair_and_a_non_finite_score(
    pg_world: World, pg_source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(pg_world, pg_source, scene.set_id)
    assert await pg_source.publish_result(pending, analysis()) is True
    low, high = sorted(scene.users[:2])
    problem = scene.problems[0]

    def row(first: str, second: str, score: float) -> dict[str, object]:
        return {
            "problem_set_id": scene.set_id,
            "problem_id": problem,
            "user_low_id": first,
            "user_high_id": second,
            "score": score,
            "submission_low_id": scene.submissions[first, problem],
            "submission_high_id": scene.submissions[second, problem],
        }

    for bad in (row(high, low, 0.5), row(low, high, float("nan")), row(low, high, float("inf"))):
        async with pg_world.session() as session:
            with pytest.raises(IntegrityError):
                await session.execute(arena_similarity_pairs.insert().values(**bad))
    async with pg_world.session() as session:
        await session.execute(arena_similarity_pairs.insert().values(**row(low, high, 0.5)))
        await session.commit()
        assert (
            await session.scalar(
                select(func.count())
                .select_from(arena_similarity_pairs)
                .where(arena_similarity_pairs.c.problem_set_id == scene.set_id)
            )
            == 1
        )
        await session.execute(
            delete(arena_similarity_runs).where(arena_similarity_runs.c.problem_set_id == scene.set_id)
        )
        await session.commit()
    assert await pg_world.pairs(scene.set_id) == []
