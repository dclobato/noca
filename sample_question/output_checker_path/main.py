# NOCA -- Next Online Contest Administrator
# Copyright (c) 2026 The NOCA Authors (see AUTHORS)
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

# Input (from standard input):
#   Line 1: N P Q, where N is the number of vertices (1 <= N <= 100000),
#   P is the start vertex, and Q is the destination. Vertices are numbered 1 to N.
#   The next N lines describe vertices 1 through N in that order.
#   The line for vertex u contains K v1 v2 ... vK, where K is the number
#   of outgoing edges from u and each vi is a destination of one such edge.
#   Write 0 alone for a vertex with no outgoing edges. The edges are directed.
#   A path from P to Q is guaranteed to exist. P and Q may be the same.
#
# Example input:
#   3 1 3
#   1 2
#   1 3
#   0
#
# Output: the vertices of a simple P-to-Q path in order, separated by whitespace.

import sys
from collections import deque


def main() -> None:
    """Find a path from P to Q in a directed graph with vertices 1 through N."""
    read = sys.stdin.buffer.readline
    n, start, end = map(int, read().split())
    adjacency = [[]]
    for _ in range(n):
        _, *neighbors = map(int, read().split())
        adjacency.append(neighbors)

    parent = [0] * (n + 1)
    parent[start] = start
    pending = deque([start])
    while not parent[end]:
        vertex = pending.popleft()
        for neighbor in adjacency[vertex]:
            if not parent[neighbor]:
                parent[neighbor] = vertex
                pending.append(neighbor)

    path = [end]
    while path[-1] != start:
        path.append(parent[path[-1]])
    print(*reversed(path))


if __name__ == "__main__":
    main()
