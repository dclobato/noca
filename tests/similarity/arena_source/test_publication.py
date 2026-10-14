#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Atomic publication of controlled engine results by the Arena source.

No Dolos runs here: results are built by hand so each test isolates one
transactional rule. Each test runs on SQLite and on PostgreSQL.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from arena.models.arena_classes import ArenaClassMembership
from shared.enumerations import ArenaClassMembershipStatus
from similarity.arena_source import ArenaSimilaritySource, InvalidAnalysisResultError, closure_identity
from similarity.arena_source import source as source_module
from similarity.arena_source.validation import MAX_FAILURE_MESSAGE_LENGTH
from similarity.engine import ENGINE_ADAPTER_VERSION, AnalysisResult, DolosTimeoutError, PairScore
from similarity.sources import PendingGrouper
from tests.similarity.arena_source.world import World, analysis, pair


@dataclass
class Scene:
    """One closed set with three students who each submitted to one problem."""

    set_id: str
    problem: str
    users: list[str]
    submissions: list[str]
    extra_problem: str
    unsupported: str
    unsupported_submission: str

    def witness(self, index: int) -> tuple[str, str]:
        """Return the ``(user, submission)`` witness of a student."""
        return self.users[index], self.submissions[index]


@pytest.fixture
async def scene(world: World) -> Scene:
    problem, extra_problem = await world.problem(), await world.problem()
    users = [await world.user() for _ in range(3)]
    unsupported = await world.language()
    set_id = await world.open_set([problem, extra_problem])
    submissions = [await world.submit(user, problem, set_id, code=f"x = {index}\n") for index, user in enumerate(users)]
    unsupported_submission = await world.submit(users[0], problem, set_id, language=unsupported)
    await world.end(set_id)
    return Scene(set_id, problem, users, submissions, extra_problem, unsupported, unsupported_submission)


async def _loaded(world: World, source: ArenaSimilaritySource, set_id: str) -> PendingGrouper:
    pending = await world.pending(source, set_id)
    assert pending is not None
    await source.load(pending)
    return pending


def _three_pairs(world: World, scene: Scene) -> list[PairScore]:
    return [
        pair(world, scene.set_id, scene.problem, scene.witness(0), scene.witness(1), 1.0),
        pair(world, scene.set_id, scene.problem, scene.witness(0), scene.witness(2), 0.0),
        pair(world, scene.set_id, scene.problem, scene.witness(1), scene.witness(2), 0.4375),
    ]


async def test_a_completed_run_and_all_its_pairs_are_published_together(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    pairs = _three_pairs(world, scene)
    result = analysis(pairs, unsupported=(scene.unsupported_submission,), uncomparable=(scene.submissions[2],))

    assert await source.publish_result(pending, result) is True

    run = await world.run(scene.set_id)
    assert run is not None
    assert run["status"] == "completed"
    assert run["generation"] == closure_identity(pending.generation)
    assert (run["dolos_version"], run["engine_adapter_version"]) == ("2.9.3", ENGINE_ADAPTER_VERSION)
    assert run["engine_parameters"] == {"kgramLength": "23"}
    assert (
        run["analyzed_submission_count"],
        run["unsupported_submission_count"],
        run["uncomparable_submission_count"],
    ) == (4, 1, 1)
    assert (run["failure_code"], run["failure_message"]) == (None, None)
    assert run["started_at"] <= run["finished_at"]
    stored = {
        (row["problem_id"], row["user_low_id"], row["user_high_id"]): (
            row["score"],
            row["submission_low_id"],
            row["submission_high_id"],
        )
        for row in await world.pairs(scene.set_id)
    }
    assert stored == {
        (item.problem_id, item.participant_low, item.participant_high): (
            item.score,
            item.submission_low,
            item.submission_high,
        )
        for item in pairs
    }
    assert await world.pending(source, scene.set_id) is None


async def test_a_completed_run_may_have_no_pair(world: World, source: ArenaSimilaritySource, scene: Scene) -> None:
    pending = await _loaded(world, source, scene.set_id)

    assert await source.publish_result(pending, analysis()) is True

    run = await world.run(scene.set_id)
    assert run is not None and run["status"] == "completed"
    assert await world.pairs(scene.set_id) == []


async def test_a_failure_is_published_as_a_failed_run_without_pairs(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    error = DolosTimeoutError("Dolos did not finish\n\tin 30 s\x00 " + "x" * 2 * MAX_FAILURE_MESSAGE_LENGTH)

    assert await source.publish_failure(pending, error) is True

    run = await world.run(scene.set_id)
    assert run is not None
    assert (run["status"], run["failure_code"]) == ("failed", "DolosTimeoutError")
    message = str(run["failure_message"])
    assert message.startswith("Dolos did not finish in 30 s x")
    assert len(message) == MAX_FAILURE_MESSAGE_LENGTH
    assert (run["dolos_version"], run["engine_adapter_version"], run["engine_parameters"]) == (None, None, None)
    # One of the four loaded submissions is in a language without a parser.
    assert (
        run["analyzed_submission_count"],
        run["unsupported_submission_count"],
        run["uncomparable_submission_count"],
    ) == (4, 1, 0)
    assert await world.pairs(scene.set_id) == []
    assert await world.pending(source, scene.set_id) is None


async def test_publishing_without_a_load_stores_nothing(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await world.pending(source, scene.set_id)
    assert pending is not None

    assert await source.publish_result(pending, analysis()) is False
    assert await source.publish_failure(pending, DolosTimeoutError("late")) is False

    assert await world.run(scene.set_id) is None
    assert await world.pending(source, scene.set_id) is not None


async def test_a_second_publication_of_the_same_selection_is_refused(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    assert await source.publish_result(pending, analysis()) is True

    assert await source.publish_result(pending, analysis(_three_pairs(world, scene))) is False
    assert await source.publish_failure(pending, DolosTimeoutError("late")) is False

    run = await world.run(scene.set_id)
    assert run is not None and run["status"] == "completed"
    assert await world.pairs(scene.set_id) == []


async def test_a_superseded_selection_cannot_publish_and_does_not_disturb_the_newer_one(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    older = await _loaded(world, source, scene.set_id)
    newer = await _loaded(world, source, scene.set_id)

    assert await source.publish_result(older, analysis(_three_pairs(world, scene))) is False
    assert await source.publish_failure(older, DolosTimeoutError("late")) is False
    assert await world.run(scene.set_id) is None

    assert await source.publish_result(newer, analysis()) is True
    assert await world.pairs(scene.set_id) == []


def _swap(item: PairScore) -> PairScore:
    return dataclasses.replace(
        item,
        participant_low=item.participant_high,
        participant_high=item.participant_low,
        submission_low=item.submission_high,
        submission_high=item.submission_low,
    )


INVALID_RESULTS = {
    "witness of another participant": lambda w, s, p: analysis(
        [dataclasses.replace(p[0], submission_low=p[0].submission_high)]
    ),
    "witness that was never loaded": lambda w, s, p: analysis([dataclasses.replace(p[0], submission_low="missing")]),
    "diagonal": lambda w, s, p: analysis(
        [dataclasses.replace(p[0], participant_high=p[0].participant_low, submission_high=p[0].submission_low)]
    ),
    "non-canonical order": lambda w, s, p: analysis([_swap(p[0])]),
    "score above one": lambda w, s, p: analysis([dataclasses.replace(p[0], score=1.0001)]),
    "negative score": lambda w, s, p: analysis([dataclasses.replace(p[0], score=-0.1)]),
    "NaN score": lambda w, s, p: analysis([dataclasses.replace(p[0], score=float("nan"))]),
    "infinite score": lambda w, s, p: analysis([dataclasses.replace(p[0], score=float("inf"))]),
    "duplicate pair": lambda w, s, p: analysis([p[0], dataclasses.replace(p[0], score=0.5)]),
    "another grouper": lambda w, s, p: analysis([dataclasses.replace(p[0], grouper_id="other")]),
    "problem outside the composition": lambda w, s, p: analysis([dataclasses.replace(p[0], problem_id="other")]),
    "problem of the set but not of the witnesses": lambda w, s, p: analysis(
        [dataclasses.replace(p[0], problem_id=s.extra_problem)]
    ),
    "pair language differs from the witnesses": lambda w, s, p: analysis(
        [dataclasses.replace(p[0], language_id=w.java)]
    ),
    "pair in an unsupported language": lambda w, s, p: analysis([dataclasses.replace(p[0], language_id=s.unsupported)]),
    "witness in an unsupported language": lambda w, s, p: analysis(
        [
            pair(
                w,
                s.set_id,
                s.problem,
                (s.users[0], s.unsupported_submission),
                s.witness(1),
                0.5,
            )
        ]
    ),
    "unsupported list repeats an id": lambda w, s, p: analysis(
        unsupported=(s.unsupported_submission, s.unsupported_submission)
    ),
    "unsupported list has a foreign id": lambda w, s, p: analysis(unsupported=("missing",)),
    "unsupported list has a supported submission": lambda w, s, p: analysis(unsupported=(s.submissions[0],)),
    "uncomparable list repeats an id": lambda w, s, p: analysis(uncomparable=(s.submissions[0], s.submissions[0])),
    "uncomparable list has a foreign id": lambda w, s, p: analysis(uncomparable=("missing",)),
    "submission both unsupported and uncomparable": lambda w, s, p: analysis(
        unsupported=(s.unsupported_submission,), uncomparable=(s.unsupported_submission,)
    ),
}


@pytest.mark.parametrize("case", sorted(INVALID_RESULTS))
async def test_an_invalid_result_is_rejected_and_stores_nothing(
    world: World, source: ArenaSimilaritySource, scene: Scene, case: str
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    result: AnalysisResult = INVALID_RESULTS[case](world, scene, _three_pairs(world, scene))

    with pytest.raises(InvalidAnalysisResultError):
        await source.publish_result(pending, result)

    assert await world.run(scene.set_id) is None
    assert await world.pairs(scene.set_id) == []
    assert await world.pending(source, scene.set_id) is not None
    # The attempt is gone: the same selection cannot be published afterwards.
    assert await source.publish_result(pending, analysis()) is False


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("process died"), OperationalError("INSERT", {}, Exception("connection lost"))],
    ids=["crash before commit", "database error"],
)
async def test_an_error_before_commit_leaves_no_row_and_the_set_due(
    world: World,
    source: ArenaSimilaritySource,
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    real = source_module.publish_completed

    armed = True

    async def write_then_die(*args: Any, **kwargs: Any) -> bool:
        stored = await real(*args, **kwargs)
        if armed:
            assert stored is True
            raise failure
        return stored

    monkeypatch.setattr(source_module, "publish_completed", write_then_die)

    with pytest.raises(type(failure)):
        await source.publish_result(pending, analysis(_three_pairs(world, scene)))

    assert await world.run(scene.set_id) is None
    assert await world.pairs(scene.set_id) == []
    armed = False
    retry = await _loaded(world, source, scene.set_id)
    assert await source.publish_result(retry, analysis(_three_pairs(world, scene))) is True
    assert len(await world.pairs(scene.set_id)) == 3


async def test_enrolment_changes_touch_neither_table_and_need_no_new_analysis(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    assert await source.publish_result(pending, analysis(_three_pairs(world, scene))) is True
    run, pairs = await world.run(scene.set_id), await world.pairs(scene.set_id)

    for status in (ArenaClassMembershipStatus.REMOVED, ArenaClassMembershipStatus.ACTIVE):
        async with world.session() as session:
            await session.merge(
                ArenaClassMembership(
                    class_id=world.class_id, user_id=scene.users[0], event_date=date.today(), status=status.value
                )
            )
            await session.commit()

        assert await world.run(scene.set_id) == run
        assert await world.pairs(scene.set_id) == pairs
        assert await world.pending(source, scene.set_id) is None


async def test_no_diagnostic_or_row_carries_source_code(
    world: World, source: ArenaSimilaritySource, scene: Scene
) -> None:
    pending = await _loaded(world, source, scene.set_id)
    assert await source.publish_result(pending, analysis(_three_pairs(world, scene))) is True

    run = await world.run(scene.set_id)
    assert run is not None
    stored = repr(run) + repr(await world.pairs(scene.set_id))
    assert "x = " not in stored
