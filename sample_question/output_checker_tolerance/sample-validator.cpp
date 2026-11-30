// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <regex>
#include <string>

int main() {
    constexpr double absolute_tolerance = 1e-6;
    constexpr double relative_tolerance = 1e-6;
    std::ifstream input("/data/testcase.in");
    std::ifstream output("/data/contestant.out");
    double x, y;
    if (!output || !(input >> x >> y) || !std::isfinite(x) || !std::isfinite(y)) return 3;

    const std::regex decimal(R"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)");
    std::string token, extra;
    if (!(output >> token) || (output >> extra) || token.size() > 255 || !std::regex_match(token, decimal)) {
        if (output.bad()) return 3;
        std::cout << "Print one finite decimal number.\n";
        return 1;
    }
    if (output.bad()) return 3;
    const double actual = std::strtod(token.c_str(), nullptr);
    const double expected = std::hypot(x, y) / 1000.0;
    const double allowed_error = std::max(absolute_tolerance, relative_tolerance * std::abs(expected));
    if (!std::isfinite(actual) || std::abs(actual - expected) > allowed_error) {
        std::cout << "The distance is outside the allowed tolerance.\n";
        return 1;
    }
    return 0;
}
