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

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.util.StringTokenizer;

class Main {
    public static void main(String[] args) throws Exception {
        var input = new BufferedReader(new InputStreamReader(System.in));
        var header = new StringTokenizer(input.readLine());
        int n = Integer.parseInt(header.nextToken());
        int start = Integer.parseInt(header.nextToken());
        int end = Integer.parseInt(header.nextToken());
        int[][] adjacency = new int[n + 1][];
        for (int vertex = 1; vertex <= n; vertex++) {
            var row = new StringTokenizer(input.readLine());
            int degree = Integer.parseInt(row.nextToken());
            adjacency[vertex] = new int[degree];
            for (int index = 0; index < degree; index++) {
                adjacency[vertex][index] = Integer.parseInt(row.nextToken());
            }
        }

        int[] parent = new int[n + 1];
        int[] queue = new int[n];
        int tail = 0;
        parent[start] = start;
        queue[tail++] = start;
        for (int head = 0; head < tail && parent[end] == 0; head++) {
            int vertex = queue[head];
            for (int neighbor : adjacency[vertex]) {
                if (parent[neighbor] == 0) {
                    parent[neighbor] = vertex;
                    queue[tail++] = neighbor;
                }
            }
        }

        int length = 0;
        for (int vertex = end; vertex != start; vertex = parent[vertex]) queue[length++] = vertex;
        var path = new StringBuilder().append(start);
        while (length > 0) path.append(' ').append(queue[--length]);
        System.out.println(path);
    }
}
