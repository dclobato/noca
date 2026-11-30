// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.StringTokenizer;
import java.util.regex.Pattern;

class Main {
    private static final double ABSOLUTE_TOLERANCE = 1e-6;
    private static final double RELATIVE_TOLERANCE = 1e-6;
    private static final Pattern DECIMAL = Pattern.compile(
            "[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)(?:[eE][+-]?[0-9]+)?");

    private static int check() throws IOException {
        var input = new StringTokenizer(Files.readString(Path.of("/data/testcase.in")));
        double x = Double.parseDouble(input.nextToken());
        double y = Double.parseDouble(input.nextToken());
        double expected = Math.hypot(x, y) / 1000.0;
        if (!Double.isFinite(expected)) return 3;

        String answer = Files.readString(Path.of("/data/contestant.out"), StandardCharsets.ISO_8859_1);
        var tokens = Pattern.compile("\\S+").matcher(answer);
        if (!tokens.find()) {
            System.out.println("Print one finite decimal number.");
            return 1;
        }
        String token = tokens.group();
        if (tokens.find() || token.length() > 255 || !DECIMAL.matcher(token).matches()) {
            System.out.println("Print one finite decimal number.");
            return 1;
        }

        double actual = Double.parseDouble(token);
        double allowedError = Math.max(ABSOLUTE_TOLERANCE, RELATIVE_TOLERANCE * Math.abs(expected));
        if (!Double.isFinite(actual) || Math.abs(actual - expected) > allowedError) {
            System.out.println("The distance is outside the allowed tolerance.");
            return 1;
        }
        return 0;
    }

    public static void main(String[] args) {
        try {
            System.exit(check());
        } catch (IOException | RuntimeException error) {
            System.err.println(error.getMessage());
            System.exit(3);
        }
    }
}
