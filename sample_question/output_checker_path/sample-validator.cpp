// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

#include <fstream>
#include <iostream>
#include <string>
#include <vector>

int reject(const char *message) {
    std::cout << message << '\n';
    return 1;
}

int main() {
    std::ifstream input("/data/testcase.in");
    std::ifstream output("/data/contestant.out");
    int n, start, end;
    if (!output || !(input >> n >> start >> end) || n < 1 || n > 100000) return 3;

    std::vector<bool> seen(n + 1);
    std::vector<int> following(n + 1);
    int last = 0;
    for (std::string token; output >> token;) {
        if (token.size() > 6 || token[0] == '0' || token.find_first_not_of("0123456789") != std::string::npos) {
            return reject("Print a list of vertex numbers.");
        }
        const int vertex = std::stoi(token);
        if (vertex > n || seen[vertex]) return reject("Vertices must be in range and cannot repeat.");
        seen[vertex] = true;
        if (last == 0 && vertex != start) return reject("The path must start at P.");
        if (last != 0) following[last] = vertex;
        last = vertex;
    }
    if (output.bad()) return 3;
    if (last != end) return reject("The path must end at Q.");

    for (int vertex = 1; vertex <= n; ++vertex) {
        int degree;
        if (!(input >> degree) || degree < 0) return 3;
        bool found = following[vertex] == 0;
        while (degree-- > 0) {
            int neighbor;
            if (!(input >> neighbor)) return 3;
            if (neighbor == following[vertex]) found = true;
        }
        if (!found) return reject("Two consecutive vertices have no directed edge between them.");
    }
    return 0;
}
