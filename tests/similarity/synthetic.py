#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""A deterministic synthetic workload shaped like a real closed problem set.

The reference experiment behind the similarity report analyzed 35
participants, 8 problems and 727 Python submissions. This builds a workload of
the same shape from a seed, so duration and memory can be measured without
real submissions. The programs are random but structurally varied: each
attempt is a handful of generated functions, and later attempts of a
participant are small edits of the first, as real resubmissions are.
"""

from __future__ import annotations

import random
from typing import Any

_OPERATORS = ("+", "-", "*", "//", "%")
_COMPARISONS = ("<", "<=", ">", ">=", "==", "!=")


def _statement(randomizer: random.Random, depth: int) -> list[str]:
    """Generate one statement, possibly a nested block."""
    pad = "    " * depth
    kind = randomizer.choice(("assign", "assign", "loop", "branch", "call")) if depth < 3 else "assign"
    left, right = randomizer.choice("abcd"), randomizer.choice("abcd")
    number = randomizer.randint(1, 9)
    if kind == "assign":
        return [f"{pad}{left} = {left} {randomizer.choice(_OPERATORS)} ({right} + {number})"]
    if kind == "call":
        return [f"{pad}{left} = max({left}, abs({right}) - {number})"]
    if kind == "loop":
        header = f"{pad}for {randomizer.choice('ijk')} in range({number}):"
        return [header, *_statement(randomizer, depth + 1), *_statement(randomizer, depth + 1)]
    header = f"{pad}if {left} {randomizer.choice(_COMPARISONS)} {right} + {number}:"
    return [header, *_statement(randomizer, depth + 1), f"{pad}else:", *_statement(randomizer, depth + 1)]


def _function(randomizer: random.Random, name: str) -> list[str]:
    """Generate one function of a few statements."""
    lines = [f"def {name}(a, b, c, d):"]
    for _ in range(randomizer.randint(3, 6)):
        lines.extend(_statement(randomizer, 1))
    lines.append("    return a + b + c + d")
    return lines


def _program(randomizer: random.Random) -> list[list[str]]:
    """Generate a program as a list of functions."""
    return [_function(randomizer, f"step_{index}") for index in range(randomizer.randint(2, 4))]


def _render(functions: list[list[str]]) -> str:
    """Join functions into source text with a driver at the end."""
    body = "\n\n\n".join("\n".join(function) for function in functions)
    calls = "\n".join(f"print(step_{index}(1, 2, 3, 4))" for index in range(len(functions)))
    return f"{body}\n\n\n{calls}\n"


def synthetic_records(
    participants: int = 35,
    problems: int = 8,
    submissions: int = 727,
    seed: int = 302,
) -> list[dict[str, Any]]:
    """Build the workload as JSON-ready records for ``similarity.probe``.

    Every participant submits at least once to every problem; the remaining
    submissions are spread at random as further attempts.

    Args:
        participants: Number of participants.
        problems: Number of problems.
        submissions: Total number of submissions.
        seed: Seed making the workload reproducible.

    Returns:
        One record per submission, all in one grouper and in ``python3``.
    """
    randomizer = random.Random(seed)
    slots = [(participant, problem) for participant in range(participants) for problem in range(problems)]
    attempts = dict.fromkeys(slots, 1)
    for _ in range(submissions - len(slots)):
        attempts[randomizer.choice(slots)] += 1

    records = []
    for (participant, problem), count in attempts.items():
        functions = _program(randomizer)
        for attempt in range(count):
            if attempt:
                # A resubmission rewrites one function and keeps the rest.
                position = randomizer.randrange(len(functions))
                functions = [*functions]
                functions[position] = _function(randomizer, f"step_{position}")
            records.append(
                {
                    "grouper_id": "synthetic",
                    "participant_id": f"u{participant:02d}",
                    "problem_id": f"p{problem}",
                    "language_id": "python3",
                    "submission_id": f"u{participant:02d}-p{problem}-{attempt:02d}",
                    "source_code": _render(functions),
                }
            )
    return records
