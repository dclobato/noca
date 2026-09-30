#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Splitting a shell script into the steps a person types one by one.

Contract: ``&&``, ``;``, and newlines split only where the shell separates two
commands -- never inside quotes, substitutions, subshells, or compound
commands -- and ``||``/``|`` never split.
"""

from __future__ import annotations

import pytest

from shared.services.shell_steps import split_steps


@pytest.mark.parametrize(
    ("script", "steps"),
    [
        ("a && b && c", ["a", "b", "c"]),
        ("a; b\nc", ["a", "b", "c"]),
        ("echo 'x && y' && z", ["echo 'x && y'", "z"]),
        ('echo "x; y" && z', ['echo "x; y"', "z"]),
        ('echo "a \\" && b" && c', ['echo "a \\" && b"', "c"]),
        ("echo a\\;b && c", ["echo a\\;b", "c"]),
        ("x=$(a && b) && c", ["x=$(a && b)", "c"]),
        ("(cd d && make) && c", ["(cd d && make)", "c"]),
        ("echo `a && b` && c", ["echo `a && b`", "c"]),
        (
            'cp "$(swift build "$(uname -m)-x" --show)/s" s && d',
            ['cp "$(swift build "$(uname -m)-x" --show)/s" s', "d"],
        ),
        ("if grep -q x f; then echo no; exit 1; fi && b", ["if grep -q x f; then echo no; exit 1; fi", "b"]),
        ("for f in a b; do echo $f; done; c", ["for f in a b; do echo $f; done", "c"]),
        ("while true; do if x; then break; fi; done && c", ["while true; do if x; then break; fi; done", "c"]),
        ("case $x in a) b;; c) d;; esac; e", ["case $x in a) b;; c) d;; esac", "e"]),
        ("{ a; b; } && c", ["{ a; b; }", "c"]),
        ("a || b && c | d", ["a || b", "c | d"]),
        ("echo if; echo fi; c", ["echo if", "echo fi", "c"]),
        ("  a &&  && b ;", ["a", "b"]),
        ("", []),
    ],
)
def test_split_steps(script: str, steps: list[str]) -> None:
    assert split_steps(script) == steps
