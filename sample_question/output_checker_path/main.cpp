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

#include <algorithm>
#include <iostream>
#include <queue>
#include <vector>

int main() {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);

    int n, start, end;
    if (!(std::cin >> n >> start >> end)) return 1;
    std::vector<std::vector<int>> adjacency(n + 1);
    for (int vertex = 1; vertex <= n; ++vertex) {
        int degree;
        std::cin >> degree;
        adjacency[vertex].resize(degree);
        for (int &neighbor : adjacency[vertex]) std::cin >> neighbor;
    }

    std::vector<int> parent(n + 1);
    std::queue<int> pending;
    parent[start] = start;
    pending.push(start);
    while (parent[end] == 0) {
        const int vertex = pending.front();
        pending.pop();
        for (int neighbor : adjacency[vertex]) {
            if (parent[neighbor] == 0) {
                parent[neighbor] = vertex;
                pending.push(neighbor);
            }
        }
    }

    std::vector<int> path;
    for (int vertex = end; vertex != start; vertex = parent[vertex]) path.push_back(vertex);
    std::cout << start;
    for (auto vertex = path.rbegin(); vertex != path.rend(); ++vertex) {
        std::cout << ' ' << *vertex;
    }
    std::cout << '\n';
}
