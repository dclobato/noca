#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Canonical archive member names, independent of persisted storage paths."""

from __future__ import annotations

from typing import NamedTuple


class TestCaseMemberNames(NamedTuple):
    """Canonical input, output, and explanation member names."""

    input: str
    output: str
    explanation: str
    reference: str


def testcase_member_names(ordinal: int, width: int) -> TestCaseMemberNames:
    """Return names using the minimum padding required by an archive format."""
    name = f"{ordinal:0{width}d}"
    return TestCaseMemberNames(f"in/{name}.in", f"out/{name}.out", f"explanation/{name}.txt", f"reference/{name}.ref")
