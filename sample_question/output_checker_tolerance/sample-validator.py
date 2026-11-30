# NOCA -- Next Online Contest Administrator
# Copyright (c) 2026 The NOCA Authors (see AUTHORS)
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

import math
import re
import sys
from pathlib import Path

DATA = Path("/data")
ABSOLUTE_TOLERANCE = 1e-6
RELATIVE_TOLERANCE = 1e-6
DECIMAL = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def check() -> int:
    """Accept a single finite decimal within the absolute or relative tolerance."""
    x, y = map(int, (DATA / "testcase.in").read_bytes().split())
    expected = math.hypot(x, y) / 1000
    tokens = (DATA / "contestant.out").read_bytes().split()
    if len(tokens) != 1 or len(tokens[0]) > 255 or not DECIMAL.fullmatch(tokens[0]):
        print("Print one finite decimal number.")
        return 1
    actual = float(tokens[0])
    allowed_error = max(ABSOLUTE_TOLERANCE, RELATIVE_TOLERANCE * abs(expected))
    if not math.isfinite(actual) or abs(actual - expected) > allowed_error:
        print("The distance is outside the allowed tolerance.")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(check())
    except (OSError, ValueError, OverflowError) as error:
        print(error, file=sys.stderr)
        sys.exit(3)
