#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Which problem sets the Arena source finds due, and what it loads for them.

Each test runs on SQLite and on PostgreSQL. The PostgreSQL database is shared,
so a test only ever looks at the sets of its own world.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import update

from arena.models.arena_classes import ArenaClassMembership
from shared.db_schema.arena import arena_problem_sets
from shared.enumerations import ArenaClassMembershipStatus
from similarity.arena_source import ArenaSimilaritySource, AttemptInProgressError, closure_identity
from similarity.engine import DolosProcessError
from similarity.sources import SimilaritySource
from tests.similarity.arena_source.world import World, analysis


def test_the_arena_source_satisfies_the_neutral_protocol(source: ArenaSimilaritySource) -> None:
    assert isinstance(source, SimilaritySource)
    assert source.name == "arena"


async def test_a_closed_snapshotted_set_is_due_and_an_open_one_is_not(
    world: World, source: ArenaSimilaritySource
) -> None:
    problem = await world.problem()
    closed = await world.closed_set([problem])
    still_open = await world.open_set([problem])

    assert await world.pending(source, closed) is not None
    assert await world.pending(source, still_open) is None


async def test_a_set_closed_long_before_the_worker_existed_is_due(world: World, source: ArenaSimilaritySource) -> None:
    problem = await world.problem()
    old = await world.closed_set([problem], deadline=datetime.now(UTC) - timedelta(days=400))

    assert await world.pending(source, old) is not None


async def test_an_elapsed_set_without_a_snapshot_is_not_due(world: World, source: ArenaSimilaritySource) -> None:
    problem = await world.problem()
    elapsed = await world.open_set([problem])
    deadline = await world.end(elapsed, snapshot=False)

    assert await world.pending(source, elapsed) is None

    # Stamped frozen by an edit path, but its history is still to be written.
    async with world.session() as session:
        await session.execute(
            update(arena_problem_sets).where(arena_problem_sets.c.id == elapsed).values(membership_frozen_at=deadline)
        )
        await session.commit()

    assert await world.pending(source, elapsed) is None


async def test_an_empty_closed_set_is_due(world: World, source: ArenaSimilaritySource) -> None:
    empty = await world.closed_set([])

    assert await world.pending(source, empty) is not None


async def test_pending_sets_come_oldest_first_then_by_id(world: World, source: ArenaSimilaritySource) -> None:
    problem = await world.problem()
    now = datetime.now(UTC)
    newest = await world.closed_set([problem], deadline=now - timedelta(hours=1))
    oldest = await world.closed_set([problem], deadline=now - timedelta(hours=3))
    tied = [await world.closed_set([problem], deadline=now - timedelta(hours=2)) for _ in range(2)]
    mine = {newest, oldest, *tied}

    first = [item.grouper_id for item in await source.select_pending(1_000_000) if item.grouper_id in mine]
    second = [item.grouper_id for item in await source.select_pending(1_000_000) if item.grouper_id in mine]

    assert first == [oldest, *sorted(tied), newest]
    assert second == first


async def test_the_limit_bounds_the_selection(world: World, source: ArenaSimilaritySource) -> None:
    problem = await world.problem()
    for _ in range(3):
        await world.closed_set([problem])

    assert await source.select_pending(0) == []
    assert len(await source.select_pending(2)) == 2


async def test_a_published_run_is_not_due_again_whether_completed_or_failed(
    world: World, source: ArenaSimilaritySource
) -> None:
    problem = await world.problem()
    completed = await world.closed_set([problem])
    failed = await world.closed_set([problem])

    pending = await world.pending(source, completed)
    assert pending is not None
    await source.load(pending)
    assert await source.publish_result(pending, analysis()) is True
    pending = await world.pending(source, failed)
    assert pending is not None
    await source.load(pending)
    assert await source.publish_failure(pending, DolosProcessError("Dolos exited with status 1")) is True

    assert await world.pending(source, completed) is None
    assert await world.pending(source, failed) is None


async def test_each_selection_carries_its_own_token_over_the_same_closure(
    world: World, source: ArenaSimilaritySource
) -> None:
    closed = await world.closed_set([await world.problem()])

    first = await world.pending(source, closed)
    second = await world.pending(source, closed)

    assert first is not None and second is not None
    assert first.generation != second.generation
    assert closure_identity(first.generation) == closure_identity(second.generation)


async def test_load_returns_every_tied_submission_whatever_the_enrolment_or_language(
    world: World, source: ArenaSimilaritySource
) -> None:
    problem = await world.problem()
    other_problem = await world.problem()
    enrolled = await world.user()
    outsider = await world.user(enrolled=False)
    removed = await world.user()
    unsupported = await world.language()
    set_id = await world.open_set([problem, other_problem])
    expected = {
        await world.submit(enrolled, problem, set_id, code="a = 1\n"),
        await world.submit(enrolled, problem, set_id, code="a = 2\n"),
        await world.submit(enrolled, other_problem, set_id, language=world.java),
        await world.submit(outsider, problem, set_id),
        await world.submit(removed, problem, set_id, language=unsupported),
    }
    async with world.session() as session:
        session.add(
            ArenaClassMembership(
                class_id=world.class_id,
                user_id=removed,
                event_date=date.today(),
                status=ArenaClassMembershipStatus.REMOVED.value,
            )
        )
        await session.commit()
    await world.end(set_id)

    pending = await world.pending(source, set_id)
    assert pending is not None
    records = await source.load(pending)

    assert {record.submission_id for record in records} == expected
    assert {record.grouper_id for record in records} == {set_id}
    by_id = {record.submission_id: record for record in records}
    sample = next(record for record in records if record.source_code == "a = 2\n")
    assert (sample.participant_id, sample.problem_id, sample.language_id) == (enrolled, problem, world.python)
    assert len(by_id) == len(records)


async def test_load_leaves_out_private_foreign_and_off_composition_submissions(
    world: World, source: ArenaSimilaritySource
) -> None:
    problem = await world.problem()
    outside_problem = await world.problem()
    student = await world.user()
    set_id = await world.open_set([problem])
    other_set = await world.open_set([problem])
    wanted = await world.submit(student, problem, set_id)
    await world.submit(student, problem, None)
    await world.submit(student, problem, other_set)
    await world.submit(student, outside_problem, set_id)
    await world.end(set_id)

    pending = await world.pending(source, set_id)
    assert pending is not None
    records = await source.load(pending)

    assert [record.submission_id for record in records] == [wanted]


async def test_a_purged_problem_contributes_no_record_and_changes_the_closure(
    world: World, source: ArenaSimilaritySource
) -> None:
    kept = await world.problem()
    purged = await world.problem()
    first, second = await world.user(), await world.user()
    set_id = await world.open_set([kept, purged])
    kept_ids = {await world.submit(first, kept, set_id), await world.submit(second, kept, set_id)}
    await world.submit(first, purged, set_id)
    await world.submit(second, purged, set_id)
    await world.end(set_id)
    before = await world.pending(source, set_id)
    assert before is not None

    async with world.session() as session:
        await world.purge_problem(session, purged)
        await session.commit()
    world.problem_ids.remove(purged)

    after = await world.pending(source, set_id)
    assert after is not None
    assert closure_identity(after.generation) != closure_identity(before.generation)
    records = await source.load(after)
    assert {record.submission_id for record in records} == kept_ids
    assert {record.problem_id for record in records} == {kept}
    # Selected before the purge: no longer the current closure, so nothing loads.
    assert await source.load(before) == ()


async def test_loading_the_same_selection_twice_is_refused(world: World, source: ArenaSimilaritySource) -> None:
    set_id = await world.closed_set([await world.problem()])
    pending = await world.pending(source, set_id)
    assert pending is not None
    await source.load(pending)

    with pytest.raises(AttemptInProgressError):
        await source.load(pending)


async def test_a_reopened_then_reclosed_set_is_due_again_as_a_new_closure(
    world: World, source: ArenaSimilaritySource
) -> None:
    problem = await world.problem()
    set_id = await world.closed_set([problem])
    first = await world.pending(source, set_id)
    assert first is not None
    await source.load(first)
    assert await source.publish_result(first, analysis()) is True

    await world.reopen(set_id)
    assert await world.pending(source, set_id) is None
    assert await world.run(set_id) is None
    await world.end(set_id)

    second = await world.pending(source, set_id)
    assert second is not None
    assert closure_identity(second.generation) != closure_identity(first.generation)
