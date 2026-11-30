#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""GNU dialects survive seed generation and runtime registry loading."""

import pytest

from shared.language_registry import default_language_seed_rows, registry_from_rows


@pytest.mark.parametrize(
    ("language_id", "expected"),
    [
        (
            "gcc-c17",
            ["gcc", "-std=gnu17", "-O2", "-D_GNU_SOURCE", "-o", "/sandbox/solution", "/sandbox/source.c", "-lm"],
        ),
        ("gcc-cpp23", ["g++", "-std=gnu++23", "-O2", "-o", "/sandbox/solution", "/sandbox/source.cpp"]),
    ],
)
def test_gnu_commands_survive_seed_to_runtime(language_id: str, expected: list[str]) -> None:
    """Preserve the complete judge command through the database row contract."""
    rows = default_language_seed_rows()
    seed = next(row for row in rows if row["id"] == language_id)

    assert seed["compile_cmd"] == expected
    assert registry_from_rows(rows)[language_id].compile_cmd == expected
