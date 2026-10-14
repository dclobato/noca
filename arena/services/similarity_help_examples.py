#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Fictional guide examples, using the real line diff and reading functions.

Source examples have illustrative Dolos scores, not measurements. Synthetic
stored scores demonstrate the reader's actual grouping and color rules without
running the engine, importing the worker, or reading any student data.
"""

from dataclasses import dataclass
from typing import Any

from arena.services.similarity_report.pair_diff import PairDiff, build_pair_diff
from shared.services.similarity_reading import PairScoreInput, Participant, Problem, SimilarityReading, read_similarity


@dataclass(frozen=True, slots=True)
class SourceExample:
    """Two fictional Python sources with the pair screen's actual line diff."""

    key: str
    title: str
    left: str
    right: str
    explanation: str
    diff: PairDiff


@dataclass(frozen=True, slots=True)
class HelpExamples:
    """Source examples and two readings of invented stored scores."""

    sources: tuple[SourceExample, ...]
    chain: SimilarityReading
    short_problem: SimilarityReading

    def chain_graph(self) -> dict[str, Any]:
        """Describe the chain example in the shape of the report's graph input.

        Returns:
            Participants and groups with their support edges, JSON-ready. The
            names are fictional and no evidence (scores, pair URLs) is carried.
        """
        return {
            "participants": [{"user_id": item, "name": f"Student {item}"} for item in self.chain.participants],
            "groups": [
                {
                    "members": list(group.members),
                    "edges": [
                        {
                            "low": edge.participant_low,
                            "high": edge.participant_high,
                            "count": edge.count,
                            "evidence": [],
                        }
                        for edge in group.edges
                    ],
                }
                for group in self.chain.groups
            ],
        }


def _source(key: str, title: str, left: str, right: str, explanation: str) -> SourceExample:
    """Build an example with the same line matcher used on the pair screen."""
    return SourceExample(key, title, left, right, explanation, build_pair_diff(left, right))


def _score(problem: str, low: str, high: str, score: float) -> PairScoreInput:
    """Represent an invented stored score, with fictional witness identifiers."""
    return PairScoreInput(problem, low, high, score, f"{problem}-{low}", f"{problem}-{high}")


def build_help_examples() -> HelpExamples:
    """Build small, deterministic examples with no database or engine access.

    Returns:
        Exact displayed sources and real readings over synthetic input scores.
    """
    sources = (
        _source(
            "renamed",
            "Renamed identifiers",
            "def total(values):\n    result = 0\n    for value in values:\n"
            "        result += value\n    return result\n",
            "def sum_items(items):\n    answer = 0\n    for item in items:\n"
            "        answer += item\n    return answer\n",
            "Illustrative structural score: 1.0. Renaming can preserve structure "
            "while the line diff marks changed text.",
        ),
        _source(
            "literal",
            "Same structure, different verdicts",
            'count = int(input())\nif count > 1:\n    print("todos")\nelse:\n    print("um")\n',
            'count = int(input())\nif count > 1:\n    print("todas")\nelse:\n    print("um")\n',
            "Illustrative structural score: 1.0. If the required output is 'todas', the left example could get WA "
            "and the right AC. These verdicts are fictional, not judge executions.",
        ),
        _source(
            "whitespace",
            "Only whitespace changed",
            "values = [1, 2, 3]\nprint(sum(values))\n",
            "values=[1,2,3]\nprint( sum(values) )\n",
            "Illustrative structural score: 1.0. Spaces within a line are visible to the text diff. "
            "Line endings or a final newline alone are reported separately, without changed-line highlighting.",
        ),
    )
    chain = read_similarity(
        participants=[Participant(identifier) for identifier in ("A", "B", "C", "D")],
        problems=[Problem("P1"), Problem("P2")],
        scores=[
            *[
                _score(problem, low, high, score)
                for problem in ("P1", "P2")
                for low, high, score in (("A", "B", 0.95), ("B", "C", 0.97), ("A", "C", 0.2))
            ],
            _score("P1", "A", "D", 0.0),
        ],
    )
    short_problem = read_similarity(
        participants=[Participant(identifier) for identifier in ("A", "B", "C")],
        problems=[Problem("short")],
        scores=[
            _score("short", low, high, score)
            for low, high, score in (("A", "B", 0.94), ("A", "C", 0.96), ("B", "C", 0.98))
        ],
    )
    return HelpExamples(sources, chain, short_problem)
