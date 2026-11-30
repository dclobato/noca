// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>

enum { MAX_VERTICES = 100000 };

static int seen[MAX_VERTICES + 1];
static int following[MAX_VERTICES + 1];

static int reject(const char *message) {
    puts(message);
    return 1;
}

/* Read an ASCII vertex without letting an oversized integer overflow. */
static int read_vertex(FILE *output, int *vertex) {
    int byte;
    do {
        byte = fgetc(output);
    } while (isspace(byte));
    if (byte == EOF) return 0;
    if (byte < '1' || byte > '9') return -1;
    int value = 0;
    int digits = 0;
    do {
        if (byte < '0' || byte > '9' || ++digits > 6) return -1;
        value = value * 10 + byte - '0';
        byte = fgetc(output);
    } while (byte != EOF && !isspace(byte));
    *vertex = value;
    return 1;
}

int main(void) {
    FILE *input = fopen("/data/testcase.in", "rb");
    FILE *output = fopen("/data/contestant.out", "rb");
    int n, start, end;
    if (!input || !output || fscanf(input, "%d%d%d", &n, &start, &end) != 3 || n < 1 || n > MAX_VERTICES) return 3;

    int last = 0;
    int vertex;
    int read;
    while ((read = read_vertex(output, &vertex)) > 0) {
        if (vertex > n || seen[vertex]) return reject("Vertices must be in range and cannot repeat.");
        seen[vertex] = 1;
        if (!last && vertex != start) return reject("The path must start at P.");
        if (last) following[last] = vertex;
        last = vertex;
    }
    if (ferror(output)) return 3;
    if (read < 0) return reject("Print a list of vertex numbers.");
    if (last != end) return reject("The path must end at Q.");

    for (vertex = 1; vertex <= n; ++vertex) {
        int degree;
        if (fscanf(input, "%d", &degree) != 1 || degree < 0) return 3;
        int found = following[vertex] == 0;
        while (degree-- > 0) {
            int neighbor;
            if (fscanf(input, "%d", &neighbor) != 1) return 3;
            if (neighbor == following[vertex]) found = 1;
        }
        if (!found) return reject("Two consecutive vertices have no directed edge between them.");
    }
    fclose(output);
    fclose(input);
    return 0;
}
