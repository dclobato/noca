// NOCA -- Next Online Contest Administrator
// Copyright (c) 2026 The NOCA Authors (see AUTHORS)
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>

static const double absolute_tolerance = 1e-6;
static const double relative_tolerance = 1e-6;

static int is_decimal(const char *token) {
    if (*token == '+' || *token == '-') ++token;
    int digits = 0;
    while (isdigit((unsigned char)*token)) {
        ++digits;
        ++token;
    }
    if (*token == '.') {
        ++token;
        while (isdigit((unsigned char)*token)) {
            ++digits;
            ++token;
        }
    }
    if (digits == 0) return 0;
    if (*token == 'e' || *token == 'E') {
        ++token;
        if (*token == '+' || *token == '-') ++token;
        if (!isdigit((unsigned char)*token)) return 0;
        while (isdigit((unsigned char)*token)) ++token;
    }
    return *token == '\0';
}

int main(void) {
    FILE *input = fopen("/data/testcase.in", "rb");
    FILE *output = fopen("/data/contestant.out", "rb");
    double x, y;
    if (!input || !output || fscanf(input, "%lf%lf", &x, &y) != 2 || !isfinite(x) || !isfinite(y)) return 3;

    char token[256];
    size_t length = 0;
    int byte;
    do {
        byte = fgetc(output);
    } while (isspace(byte));
    while (byte != EOF && !isspace(byte)) {
        if (byte == 0 || length == sizeof(token) - 1) {
            puts("Print one finite decimal number.");
            return 1;
        }
        token[length++] = (char)byte;
        byte = fgetc(output);
    }
    token[length] = '\0';
    while (isspace(byte)) byte = fgetc(output);
    if (ferror(output)) return 3;
    if (byte != EOF || !is_decimal(token)) {
        puts("Print one finite decimal number.");
        return 1;
    }

    const double actual = strtod(token, NULL);
    const double expected = hypot(x, y) / 1000.0;
    const double allowed_error = fmax(absolute_tolerance, relative_tolerance * fabs(expected));
    fclose(output);
    fclose(input);
    if (!isfinite(actual) || fabs(actual - expected) > allowed_error) {
        puts("The distance is outside the allowed tolerance.");
        return 1;
    }
    return 0;
}
