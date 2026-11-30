// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// Input (from standard input):
//   Line 1: N P Q, where N is the number of vertices (1 <= N <= 100000),
//   P is the start vertex, and Q is the destination. Vertices are numbered 1 to N.
//   The next N lines describe vertices 1 through N in that order.
//   The line for vertex u contains K v1 v2 ... vK, where K is the number
//   of outgoing edges from u and each vi is a destination of one such edge.
//   Write 0 alone for a vertex with no outgoing edges. The edges are directed.
//   A path from P to Q is guaranteed to exist. P and Q may be the same.
//
// Example input:
//   3 1 3
//   1 2
//   1 3
//   0
//
// Output: the vertices of a simple P-to-Q path in order, separated by whitespace.

#include <stdio.h>
#include <stdlib.h>

enum { MAX_VERTICES = 100000 };

static int *adjacency[MAX_VERTICES + 1];
static int degrees[MAX_VERTICES + 1];
static int parents[MAX_VERTICES + 1];
static int queue[MAX_VERTICES];

int main(void) {
    int n, start, end;
    if (scanf("%d%d%d", &n, &start, &end) != 3 || n < 1 || n > MAX_VERTICES) return 1;
    for (int vertex = 1; vertex <= n; ++vertex) {
        int degree;
        if (scanf("%d", &degree) != 1 || degree < 0) return 1;
        degrees[vertex] = degree;
        if (degree == 0) continue;
        adjacency[vertex] = malloc((size_t)degree * sizeof(int));
        if (!adjacency[vertex]) return 1;
        for (int index = 0; index < degree; ++index) {
            if (scanf("%d", &adjacency[vertex][index]) != 1) return 1;
        }
    }

    int tail = 0;
    parents[start] = start;
    queue[tail++] = start;
    for (int head = 0; head < tail && parents[end] == 0; ++head) {
        int vertex = queue[head];
        for (int index = 0; index < degrees[vertex]; ++index) {
            int neighbor = adjacency[vertex][index];
            if (parents[neighbor] == 0) {
                parents[neighbor] = vertex;
                queue[tail++] = neighbor;
            }
        }
    }

    int length = 0;
    for (int vertex = end; vertex != start; vertex = parents[vertex]) queue[length++] = vertex;
    printf("%d", start);
    while (length > 0) printf(" %d", queue[--length]);
    putchar('\n');
    for (int vertex = 1; vertex <= n; ++vertex) free(adjacency[vertex]);
    return 0;
}
