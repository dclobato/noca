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

import java.util.Locale;
import java.util.Scanner;

class Main {
    public static void main(String[] args) {
        try (var input = new Scanner(System.in)) {
            input.useLocale(Locale.ROOT);
            double x = input.nextDouble();
            double y = input.nextDouble();
            System.out.printf(Locale.ROOT, "%.12f%n", Math.hypot(x, y) / 1000.0);
        }
    }
}
