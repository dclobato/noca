#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``scripts/build_pkg.py`` builds packages the importers' reader accepts (#377)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from scripts.build_pkg import main
from shared.services.problem_package import read_problem_package
from shared.services.problem_package.constants import (
    DEFAULT_OUTPUT_LIMIT_BYTES,
)

CHECKER_CPP = b"int main() { return 0; }\n"


def make_problem(root: Path, name: str = "problema", *, cases: int = 3, samples: tuple[int, ...] = (1,)) -> Path:
    """Write a minimal problem directory with `cases` cases, the first ones public."""
    src = root / name
    tests = src / "tests"
    (tests / "explanation").mkdir(parents=True)
    (src / "statement.md").write_text("# Problema: Soma\n\nSome dois números.\n", encoding="utf-8")
    (src / "editorial.md").write_text("Basta somar.\n", encoding="utf-8")
    (src / "release-policy.txt").write_text("always\n", encoding="utf-8")
    (src / "difficulty.txt").write_text("1.5\n", encoding="utf-8")
    (src / "categ.txt").write_text("Matemática\n", encoding="utf-8")
    for n in range(1, cases + 1):
        (tests / f"{n:02d}.in").write_text(f"{n} {n}\n", encoding="utf-8")
        (tests / f"{n:02d}.out").write_text(f"{2 * n}\n", encoding="utf-8")
    for n in samples:
        (tests / "explanation" / f"{n:02d}.txt").write_text(f"Caso {n}.\n", encoding="utf-8")
    return src


def build(tmp_path: Path, src: Path, *extra: str) -> tuple[int, Path]:
    """Run the script and return its exit code and the package path."""
    out = tmp_path / "packages"
    return main(["-o", str(out), *extra, str(src)]), out / f"{src.name}.zip"


def problem_json(zip_path: Path) -> dict[str, object]:
    with zipfile.ZipFile(zip_path) as archive:
        return json.loads(archive.read("problem.json"))


def members(zip_path: Path) -> list[str]:
    with zipfile.ZipFile(zip_path) as archive:
        return archive.namelist()


def test_a_standard_problem_packages_every_output_at_the_current_format(tmp_path: Path) -> None:
    code, zip_path = build(tmp_path, make_problem(tmp_path))

    assert code == 0
    meta = problem_json(zip_path)
    assert meta["format_version"] == 6
    assert meta["validator_type"] == "standard"
    assert meta["custom_validator"] is None
    assert meta["title"] == "Soma"
    assert meta["expected_difficulty"] == 15
    assert meta["sample_testcases"] == [1]
    assert [name for name in members(zip_path) if name.startswith("out/")] == [
        "out/0001.out",
        "out/0002.out",
        "out/0003.out",
    ]
    with read_problem_package(zip_path) as staged:
        assert staged.package.warnings == ()
        assert [case.is_sample for case in staged.package.test_cases] == [True, False, False]


def test_a_cpp_checker_problem_is_version_6_with_private_references(tmp_path: Path) -> None:
    src = make_problem(tmp_path, cases=3, samples=(1,))
    (src / "checker.cpp").write_bytes(CHECKER_CPP)
    (src / "tests" / "01.ref").write_text("2\n", encoding="utf-8")
    (src / "tests" / "03.ref").write_text("", encoding="utf-8")

    code, zip_path = build(tmp_path, src)

    assert code == 0
    meta = problem_json(zip_path)
    assert meta["format_version"] == 6
    assert meta["validator_type"] == "checker"
    assert meta["custom_validator"] == {"language_id": "gcc-cpp23", "source_file": "validator/validator.cpp"}
    names = members(zip_path)
    assert [name for name in names if name.startswith("out/")] == ["out/0001.out"]
    assert [name for name in names if name.startswith("reference/")] == ["reference/0001.ref", "reference/0003.ref"]
    with read_problem_package(zip_path) as staged:
        package = staged.package
        assert package.warnings == ()
        assert package.validator is not None and package.validator.language_id == "gcc-cpp23"
        refs = {case.ordinal: case.reference_path for case in package.test_cases}
        assert refs[1] is not None and refs[1].read_bytes() == b"2\n"
        assert refs[2] is None
        assert refs[3] is not None and refs[3].read_bytes() == b""


def test_a_python_checker_is_packaged_as_validator_py(tmp_path: Path) -> None:
    src = make_problem(tmp_path)
    (src / "checker.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    code, zip_path = build(tmp_path, src)

    assert code == 0
    assert problem_json(zip_path)["custom_validator"] == {
        "language_id": "python3",
        "source_file": "validator/validator.py",
    }
    assert "validator/validator.py" in members(zip_path)


def test_a_checker_problem_needs_no_secret_outputs(tmp_path: Path) -> None:
    src = make_problem(tmp_path, cases=3, samples=(1,))
    (src / "checker.cpp").write_bytes(CHECKER_CPP)
    for n in (2, 3):
        (src / "tests" / f"{n:02d}.out").unlink()

    code, zip_path = build(tmp_path, src)

    assert code == 0
    assert [name for name in members(zip_path) if name.startswith("in/")] == ["in/0001.in", "in/0002.in", "in/0003.in"]


def test_the_automatic_output_limit_counts_unpackaged_secret_outputs(tmp_path: Path) -> None:
    src = make_problem(tmp_path, cases=2, samples=(1,))
    (src / "checker.cpp").write_bytes(CHECKER_CPP)
    (src / "tests" / "02.out").write_bytes(b"x" * 100_000)

    code, zip_path = build(tmp_path, src, "--output-limit", "auto")

    assert code == 0
    assert problem_json(zip_path)["output_limit_in_bytes"] == 150_000
    assert "out/0002.out" not in members(zip_path)


def test_the_automatic_output_limit_keeps_the_default_without_outputs(tmp_path: Path) -> None:
    src = make_problem(tmp_path, cases=2, samples=())
    (src / "checker.cpp").write_bytes(CHECKER_CPP)
    for n in (1, 2):
        (src / "tests" / f"{n:02d}.out").unlink()

    code, zip_path = build(tmp_path, src, "--output-limit", "auto")

    assert code == 0
    assert problem_json(zip_path)["output_limit_in_bytes"] == DEFAULT_OUTPUT_LIMIT_BYTES


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        (lambda src: (src / "checker.py").write_text("pass\n"), "keep only one of"),
        (lambda src: (src / "checker.cpp").unlink(), "reference files need a checker"),
        (lambda src: (src / "tests" / "09.ref").write_text("x\n"), "reference without a matching .in"),
        (lambda src: (src / "tests" / "01.out").unlink(), "a checker sample needs one"),
        (lambda src: (src / "release-policy.txt").write_text("later\n"), "expected one of never, always, after_ac"),
    ],
    ids=["two-checkers", "ref-without-checker", "orphan-ref", "sample-without-output", "bad-release-policy"],
)
def test_an_invalid_directory_fails_with_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arrange: object, message: str
) -> None:
    src = make_problem(tmp_path)
    (src / "checker.cpp").write_bytes(CHECKER_CPP)
    (src / "tests" / "01.ref").write_text("2\n", encoding="utf-8")
    arrange(src)  # type: ignore[operator]

    code, zip_path = build(tmp_path, src)

    assert code == 1
    assert message in capsys.readouterr().err


def test_a_standard_case_without_output_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = make_problem(tmp_path)
    (src / "tests" / "02.out").unlink()

    code, _ = build(tmp_path, src)

    assert code == 1
    assert "test case 02 has no .out or .sol file" in capsys.readouterr().err


INTERACTOR_PY = b"import sys\nprint(3)\nsys.exit(0)\n"


def make_interactive(root: Path, *, interactions: int = 2) -> Path:
    """Write an input-only interactive problem with `interactions` sample transcripts."""
    src = make_problem(root, "interativo", cases=3, samples=(1,))
    for n in range(1, 4):
        (src / "tests" / f"{n:02d}.out").unlink()
    (src / "interactor.py").write_bytes(INTERACTOR_PY)
    folder = src / "interaction"
    (folder / "explanation").mkdir(parents=True)
    for n in range(1, interactions + 1):
        (folder / f"{n:02d}.txt").write_text(f"> {n}\n< {n + 1}\n> \n", encoding="utf-8")
    if interactions:
        (folder / "explanation" / "01.txt").write_text("O programa responde $n+1$.\n", encoding="utf-8")
    return src


def test_an_interactive_problem_has_input_only_cases_and_sample_interactions(tmp_path: Path) -> None:
    code, zip_path = build(tmp_path, make_interactive(tmp_path))

    assert code == 0
    meta = problem_json(zip_path)
    assert meta["format_version"] == 6
    assert meta["validator_type"] == "interactive"
    assert meta["custom_validator"] == {"language_id": "python3", "source_file": "validator/validator.py"}
    # The explanation is kept, but an interactive problem has no public cases.
    assert meta["sample_testcases"] == []
    names = members(zip_path)
    assert not [name for name in names if name.startswith(("out/", "reference/"))]
    assert "explanation/0001.txt" in names
    assert [name for name in names if name.startswith("interaction/")] == [
        "interaction/001.explain",
        "interaction/001.interaction",
        "interaction/002.interaction",
    ]
    with read_problem_package(zip_path) as staged:
        package = staged.package
        assert package.warnings == ()
        assert package.validator is not None and package.validator.language_id == "python3"
        assert [case.is_sample for case in package.test_cases] == [False, False, False]
        first, second = package.interactions
        assert first.transcript["lines"] == [
            {"dir": "validator", "line": "1"},
            {"dir": "user", "line": "2"},
            {"dir": "validator", "line": ""},
        ]
        assert first.explanation == "O programa responde $n+1$."
        assert second.explanation is None


def test_a_cpp_interactor_is_packaged_as_validator_cpp(tmp_path: Path) -> None:
    src = make_interactive(tmp_path)
    (src / "interactor.py").unlink()
    (src / "interactor.cpp").write_bytes(CHECKER_CPP)

    code, zip_path = build(tmp_path, src)

    assert code == 0
    assert problem_json(zip_path)["custom_validator"] == {
        "language_id": "gcc-cpp23",
        "source_file": "validator/validator.cpp",
    }


def test_an_interactive_problem_without_interactions_still_builds(tmp_path: Path) -> None:
    code, zip_path = build(tmp_path, make_interactive(tmp_path, interactions=0))

    assert code == 0
    assert not [name for name in members(zip_path) if name.startswith("interaction/")]


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        (lambda src: (src / "tests" / "02.out").write_text("3\n"), "interactive cases are input-only"),
        (lambda src: (src / "tests" / "02.ref").write_text("3\n"), "interactive cases are input-only"),
        (lambda src: (src / "checker.cpp").write_bytes(CHECKER_CPP), "keep only one of"),
        (lambda src: (src / "interactor.cpp").write_bytes(CHECKER_CPP), "keep only one of"),
        (lambda src: (src / "interactor.py").unlink(), "sample interactions need an interactor"),
        (lambda src: (src / "interaction" / "02.txt").write_text("> 1\n<2\n"), "02.txt: Line 2"),
        (lambda src: (src / "interaction" / "explanation" / "07.txt").write_text("x\n"), "explanation without"),
        (
            lambda src: [(src / "interaction" / f"{n:02d}.txt").write_text("> 1\n") for n in range(3, 7)],
            "at most 5 sample interactions, found 6",
        ),
    ],
    ids=[
        "output-file",
        "reference-file",
        "checker-and-interactor",
        "two-interactors",
        "interactions-without-interactor",
        "malformed-transcript",
        "orphan-interaction-explanation",
        "too-many-interactions",
    ],
)
def test_an_invalid_interactive_directory_fails_with_a_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arrange: object, message: str
) -> None:
    src = make_interactive(tmp_path)
    arrange(src)  # type: ignore[operator]

    code, _ = build(tmp_path, src)

    assert code == 1
    assert message in capsys.readouterr().err
