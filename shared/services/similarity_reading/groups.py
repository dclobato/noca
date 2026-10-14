#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Groups of participants and the display order they impose.

Two participants are linked when their count reaches N. A group is a connected
component of that graph with at least two participants. It is not a clique:
with A-B and B-C linked, A and C share a group without sharing an edge, so each
group comes with the edges that actually hold it together and the problems
behind each one.

Display order: groups from the largest to the smallest, ties broken by the key
of their first member; inside a group, members by key; then every participant
in no group, by key. Each group is therefore contiguous in every matrix, and
the order depends only on keys and scores, never on input positions.

A group says that solutions were recurrently alike. It does not tell working
together from copying, and gives no direction.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .aggregation import PairCount
from .projection import PairKey, ProjectedScores
from .types import EdgeEvidence, Group, Participant, SupportEdge


def _find(parent: dict[str, str], item: str) -> str:
    """Return the representative of an item's component, compressing the path."""
    root = item
    while parent[root] != root:
        root = parent[root]
    while parent[item] != root:
        parent[item], item = root, parent[item]
    return root


def _components(identifiers: Sequence[str], linked: Mapping[PairKey, PairCount]) -> list[list[str]]:
    """Return the connected components with at least two members.

    Members keep the order of ``identifiers``; components are sorted by size,
    largest first, then by the position of their first member.
    """
    parent = {identifier: identifier for identifier in identifiers}
    for low, high in linked:
        parent[_find(parent, low)] = _find(parent, high)
    members: dict[str, list[str]] = {}
    for identifier in identifiers:
        members.setdefault(_find(parent, identifier), []).append(identifier)
    rank = {identifier: index for index, identifier in enumerate(identifiers)}
    components = [component for component in members.values() if len(component) > 1]
    return sorted(components, key=lambda component: (-len(component), rank[component[0]]))


def _support_edge(pair: PairKey, counted: PairCount, scores: ProjectedScores) -> SupportEdge:
    """Build one edge with the problems and witnesses that produced it."""
    evidence = []
    for problem_id in counted.matched_problems:
        score = scores[problem_id][pair]
        evidence.append(EdgeEvidence(problem_id, score.score, score.submission_low, score.submission_high))
    return SupportEdge(pair[0], pair[1], counted.count, tuple(evidence))


def form_groups(
    participants: Sequence[Participant],
    counts: Mapping[PairKey, PairCount],
    minimum_problems: int | None,
    scores: ProjectedScores,
) -> tuple[tuple[Group, ...], tuple[str, ...]]:
    """Form the groups and derive the display order of the universe.

    Args:
        participants: The universe, already in key order.
        counts: The recurrence of each compared pair.
        minimum_problems: The effective N, or ``None`` when it does not apply,
            in which case there is no group.
        scores: The projected scores, for the evidence of each edge.

    Returns:
        The groups, and every participant identifier in display order.
    """
    identifiers = [participant.participant_id for participant in participants]
    if minimum_problems is None:
        return (), tuple(identifiers)

    linked = {pair: counted for pair, counted in counts.items() if counted.count >= minimum_problems}
    components = _components(identifiers, linked)
    grouped = {identifier for component in components for identifier in component}
    order = [identifier for component in components for identifier in component]
    order.extend(identifier for identifier in identifiers if identifier not in grouped)
    position = {identifier: index for index, identifier in enumerate(order)}

    groups: list[Group] = []
    for component in components:
        inside = set(component)
        pairs = sorted(
            (pair for pair in linked if pair[0] in inside),
            key=lambda pair: tuple(sorted((position[pair[0]], position[pair[1]]))),
        )
        edges = tuple(_support_edge(pair, linked[pair], scores) for pair in pairs)
        groups.append(Group(members=tuple(component), edges=edges))
    return tuple(groups), tuple(order)
