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
    private static int reject(String message) {
        System.out.println(message);
        return 1;
    }

    private static int check() throws IOException {
        try (var input = Files.newBufferedReader(Path.of("/data/testcase.in"))) {
            var header = new StringTokenizer(input.readLine());
            int n = Integer.parseInt(header.nextToken());
            int start = Integer.parseInt(header.nextToken());
            int end = Integer.parseInt(header.nextToken());
            if (n < 1 || n > 100_000) return 3;

            String answer = Files.readString(Path.of("/data/contestant.out"), StandardCharsets.ISO_8859_1);
            var tokens = Pattern.compile("\\S+").matcher(answer);
            var vertexPattern = Pattern.compile("[1-9][0-9]{0,5}");
            boolean[] seen = new boolean[n + 1];
            int[] following = new int[n + 1];
            int last = 0;
            while (tokens.find()) {
                String token = tokens.group();
                if (!vertexPattern.matcher(token).matches()) return reject("Print a list of vertex numbers.");
                int vertex = Integer.parseInt(token);
                if (vertex > n || seen[vertex]) return reject("Vertices must be in range and cannot repeat.");
                seen[vertex] = true;
                if (last == 0 && vertex != start) return reject("The path must start at P.");
                if (last != 0) following[last] = vertex;
                last = vertex;
            }
            if (last != end) return reject("The path must end at Q.");

            for (int vertex = 1; vertex <= n; vertex++) {
                var row = new StringTokenizer(input.readLine());
                int degree = Integer.parseInt(row.nextToken());
                boolean found = following[vertex] == 0;
                for (int index = 0; index < degree; index++) {
                    if (Integer.parseInt(row.nextToken()) == following[vertex]) found = true;
                }
                if (!found) return reject("Two consecutive vertices have no directed edge between them.");
            }
            return 0;
        }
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
