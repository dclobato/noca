#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Groups, support edges and the display order."""

from __future__ import annotations

import random

from shared.services.similarity_reading import (
    AttemptSize,
    PairScoreInput,
    Participant,
    Problem,
    RequestedParameters,
    read_similarity,
)
from tests.shared._similarity_reading_builders import people, problem_list, score

PROBLEMS = problem_list("p1", "p2", "p3", "p4")


def _link(first: str, second: str, *problems: str) -> list[PairScoreInput]:
    """Build identical-score entries for a pair on the given problems."""
    return [score(problem, first, second, 1.0) for problem in problems]


def test_edge_exists_exactly_when_the_count_reaches_the_minimum() -> None:
    """With N = 2, a pair matching twice is linked and one matching once is not."""
    scores = _link("a", "b", "p1", "p2") + _link("c", "d", "p1")

    reading = read_similarity(participants=people("a", "b", "c", "d"), problems=PROBLEMS, scores=scores)

    assert reading.parameters.minimum_problems == 2
    assert [group.members for group in reading.groups] == [("a", "b")]
    assert [(edge.participant_low, edge.participant_high, edge.count) for edge in reading.groups[0].edges] == [
        ("a", "b", 2)
    ]


def test_chain_forms_one_group_supported_only_by_its_real_edges() -> None:
    """A-B and B-C put A and C together without inventing an A-C edge."""
    scores = _link("a", "b", "p1", "p2") + _link("b", "c", "p3", "p4") + [score("p1", "a", "c", 0.1)]

    reading = read_similarity(participants=people("a", "b", "c", "lone"), problems=PROBLEMS, scores=scores)

    assert len(reading.groups) == 1
    group = reading.groups[0]
    assert group.members == ("a", "b", "c")
    assert [(edge.participant_low, edge.participant_high) for edge in group.edges] == [("a", "b"), ("b", "c")]


def test_edges_carry_the_problems_and_witnesses_that_support_them() -> None:
    """Each edge lists the counted problems with their score and submissions."""
    scores = [score("p3", "b", "a", 0.95), score("p1", "a", "b", 1.0), score("p2", "a", "b", 0.5)]

    reading = read_similarity(participants=people("a", "b"), problems=PROBLEMS, scores=scores)

    (edge,) = reading.groups[0].edges
    assert [(item.problem_id, item.score) for item in edge.evidence] == [("p1", 1.0), ("p3", 0.95)]
    assert [(item.submission_low, item.submission_high) for item in edge.evidence] == [
        ("p1:a", "p1:b"),
        ("p3:a", "p3:b"),
    ]


def test_isolated_participants_stay_in_the_order_and_out_of_the_groups() -> None:
    """Participants in no group follow the groups and appear in no group."""
    scores = _link("m", "z", "p1", "p2")

    reading = read_similarity(participants=people("a", "m", "q", "z"), problems=PROBLEMS, scores=scores)

    assert reading.participants == ("m", "z", "a", "q")
    assert {member for group in reading.groups for member in group.members} == {"m", "z"}


def test_groups_are_contiguous_and_ordered_by_size_then_first_member() -> None:
    """Larger groups come first; equal sizes follow their first member's key."""
    scores = (
        _link("x", "y", "p1", "p2")
        + _link("c", "d", "p1", "p2")
        + _link("k", "l", "p1", "p2")
        + _link("l", "n", "p1", "p2")
    )

    reading = read_similarity(
        participants=people("a", "c", "d", "k", "l", "n", "x", "y"), problems=PROBLEMS, scores=scores
    )

    assert [group.members for group in reading.groups] == [("k", "l", "n"), ("c", "d"), ("x", "y")]
    assert reading.participants == ("k", "l", "n", "c", "d", "x", "y", "a")


def test_equal_sort_keys_are_decided_by_the_identifier() -> None:
    """Ties on the display key never depend on input order."""
    participants = [Participant("u2", "Same"), Participant("u1", "Same"), Participant("u3", "Aaa")]
    problems = [Problem("q2", "x"), Problem("q1", "x")]

    reading = read_similarity(participants=participants, problems=problems, scores=[])
    mirrored = read_similarity(participants=participants[::-1], problems=problems[::-1], scores=[])

    assert reading.participants == mirrored.participants == ("u3", "u1", "u2")
    assert [problem.problem_id for problem in reading.problems] == ["q1", "q2"]
    assert reading == mirrored


def test_no_groups_when_fewer_than_two_problems_are_selected() -> None:
    """One selected problem never forms a group, however alike the pair is."""
    scores = _link("a", "b", "p1", "p2", "p3", "p4")
    participants = people("a", "b")

    for selection in ((), ("p1",)):
        reading = read_similarity(
            participants=participants,
            problems=PROBLEMS,
            scores=scores,
            requested=RequestedParameters(problems=selection, minimum_problems=2),
        )
        assert reading.groups == ()
        assert reading.parameters.groups_applicable is False
        assert reading.participants == ("a", "b")
        assert len(reading.problems) == 4
        assert all(len(problem.cells) == 1 for problem in reading.problems)


def test_manual_minimum_changes_the_groups_without_new_scores() -> None:
    """Raising N dissolves a group formed with the automatic value."""
    scores = _link("a", "b", "p1", "p2", "p3")
    participants = people("a", "b")

    automatic = read_similarity(participants=participants, problems=PROBLEMS, scores=scores)
    manual = read_similarity(
        participants=participants, problems=PROBLEMS, scores=scores, requested=RequestedParameters(minimum_problems=4)
    )

    assert len(automatic.groups) == 1
    assert manual.groups == ()


def test_permuting_every_input_returns_the_same_reading() -> None:
    """Order of participants, problems, scores, sizes and selection is irrelevant."""
    participants = people("a", "b", "c", "d", "e", "f")
    scores = (
        _link("a", "b", "p1", "p2")
        + _link("b", "c", "p2", "p3")
        + _link("e", "f", "p1", "p4")
        + [score("p1", "a", "d", 0.3), score("p4", "c", "d", 0.0), score("p2", "d", "f", 0.89)]
    )
    sizes = [AttemptSize("p1", "a", 100), AttemptSize("p1", "b", 300), AttemptSize("p2", "c", 50)]
    selection = ["p1", "p2", "p3", "p4"]
    reference = read_similarity(participants=participants, problems=PROBLEMS, scores=scores, attempt_sizes=sizes)
    reference_selected = read_similarity(
        participants=participants,
        problems=PROBLEMS,
        scores=scores,
        attempt_sizes=sizes,
        requested=RequestedParameters(problems=selection),
    )
    assert reference.parameters.selected_problems == ("p1", "p2", "p3", "p4")

    rng = random.Random(304)
    for _ in range(25):
        shuffled_scores = [
            PairScoreInput(
                item.problem_id,
                item.participant_high,
                item.participant_low,
                item.score,
                item.submission_high,
                item.submission_low,
            )
            if rng.random() < 0.5
            else item
            for item in rng.sample(scores, len(scores))
        ]
        arguments = {
            "participants": rng.sample(participants, len(participants)),
            "problems": rng.sample(PROBLEMS, len(PROBLEMS)),
            "scores": shuffled_scores,
            "attempt_sizes": rng.sample(sizes, len(sizes)),
        }

        assert read_similarity(**arguments) == reference
        assert (
            read_similarity(**arguments, requested=RequestedParameters(problems=rng.sample(selection, 4)))
            == reference_selected
        )
