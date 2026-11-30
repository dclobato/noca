# NOCA -- Next Online Contest Administrator
# Copyright (c) 2026 The NOCA Authors (see AUTHORS)
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import re
import sys
from pathlib import Path

DATA = Path("/data")
VERTEX = re.compile(rb"[1-9][0-9]{0,5}")


def check() -> int:
    """Validate N P Q, then N rows of K followed by K outgoing neighbors."""
    with (DATA / "testcase.in").open("rb") as source:
        n, start, end = map(int, source.readline().split())
        if not 1 <= n <= 100_000:
            return 3
        tokens = (DATA / "contestant.out").read_bytes().split()
        if not 1 <= len(tokens) <= n or any(not VERTEX.fullmatch(token) for token in tokens):
            print("Print a nonempty list of vertex numbers.")
            return 1
        path = [int(token) for token in tokens]
        if max(path) > n or len(set(path)) != len(path):
            print("Vertices must be in range and cannot repeat.")
            return 1
        if path[0] != start or path[-1] != end:
            print("The path must start at P and end at Q.")
            return 1

        following = dict(zip(path, path[1:], strict=False))
        for vertex in range(1, n + 1):
            _, *neighbors = map(int, source.readline().split())
            if vertex in following and following[vertex] not in neighbors:
                print("Two consecutive vertices have no directed edge between them.")
                return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(check())
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit(3)
