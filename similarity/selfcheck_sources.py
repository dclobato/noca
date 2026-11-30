#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Two sources per supported language for the image self-check.

In every pair the second source is the first with its identifiers renamed and
its literals changed, so a working parser scores the pair well above zero. The
sources live in the package, not under ``tests/``, because the image build
runs the self-check and the image does not contain the test tree.
"""

from __future__ import annotations

from types import MappingProxyType

_C_FAMILY_BODY = (
    "int total = 0; int best = -1; "
    "for (int i = 0; i < n; i++) { "
    "if (v[i] % 2 == 0) { total += v[i] * i; } else { total -= v[i]; } "
    "if (total > best) { best = total; } }"
)
_C_FAMILY_BODY_COPY = (
    "int acc = 0; int top = -7; "
    "for (int k = 0; k < m; k++) { "
    "if (w[k] % 2 == 0) { acc += w[k] * k; } else { acc -= w[k]; } "
    "if (acc > top) { top = acc; } }"
)

_PYTHON = """\
import sys


def solve(values):
    total = 0
    best = None
    for index, value in enumerate(values):
        if value % 2 == 0:
            total += value * index
        else:
            total -= value
        if best is None or total > best:
            best = total
    return best, total


data = [int(token) for token in sys.stdin.read().split()]
best, total = solve(data[1 : data[0] + 1])
print(best)
print(total)
"""

_PYTHON_COPY = """\
import sys


def compute(numbers):
    acc = 0
    top = None
    for position, number in enumerate(numbers):
        if number % 2 == 0:
            acc += number * position
        else:
            acc -= number
        if top is None or acc > top:
            top = acc
    return top, acc


items = [int(piece) for piece in sys.stdin.read().split()]
top, acc = compute(items[1 : items[0] + 1])
print(top)
print(acc)
"""

# NOCA language key -> (original, renamed copy).
SELFCHECK_SOURCES = MappingProxyType(
    {
        "python3": (_PYTHON, _PYTHON_COPY),
        "pypy3": (_PYTHON, _PYTHON_COPY),
        "gcc-c17": (
            "#include <stdio.h>\nint main(void) { int n = 5; int v[5] = {1, 2, 3, 4, 5}; "
            f'{_C_FAMILY_BODY} printf("%d", best); return 0; }}\n',
            "#include <stdio.h>\nint main(void) { int m = 9; int w[5] = {9, 8, 7, 6, 5}; "
            f'{_C_FAMILY_BODY_COPY} printf("%d", top); return 0; }}\n',
        ),
        "gcc-cpp23": (
            "#include <cstdio>\nint main() { int n = 5; int v[5] = {1, 2, 3, 4, 5}; "
            f'{_C_FAMILY_BODY} std::printf("%d", best); return 0; }}\n',
            "#include <cstdio>\nint main() { int m = 9; int w[5] = {9, 8, 7, 6, 5}; "
            f'{_C_FAMILY_BODY_COPY} std::printf("%d", top); return 0; }}\n',
        ),
        "c-sharp": (
            "class A { static void Main() { int n = 5; int[] v = {1, 2, 3, 4, 5}; "
            f"{_C_FAMILY_BODY} System.Console.WriteLine(best); }} }}\n",
            "class B { static void Main() { int m = 9; int[] w = {9, 8, 7, 6, 5}; "
            f"{_C_FAMILY_BODY_COPY} System.Console.WriteLine(top); }} }}\n",
        ),
        "java": (
            "class A { public static void main(String[] a) { int n = 5; int[] v = {1, 2, 3, 4, 5}; "
            f"{_C_FAMILY_BODY} System.out.println(best); }} }}\n",
            "class B { public static void main(String[] b) { int m = 9; int[] w = {9, 8, 7, 6, 5}; "
            f"{_C_FAMILY_BODY_COPY} System.out.println(top); }} }}\n",
        ),
    }
)
