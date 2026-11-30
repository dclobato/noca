// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

// Input (from standard input):
//   One line with two space-separated integers x y, in that order.
//   They are the horizontal and vertical coordinates of a point in millimeters.
//   Both coordinates can be negative, zero, or positive, from -10^9 to 10^9.
//
// Example input:
//   3 4
//
// Output: the distance from the origin in meters, as one finite decimal number.

#include <cmath>
#include <iomanip>
#include <iostream>

int main() {
    double x, y;
    if (!(std::cin >> x >> y)) return 1;
    std::cout << std::fixed << std::setprecision(12) << std::hypot(x, y) / 1000.0 << '\n';
}
