#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Build a NOCA problem package (`full` profile) from a problem directory.

The package is format version 6 and uses the canonical member names in/0001.in,
out/0001.out and explanation/0001.txt. The validator source in the directory selects the
strategy:

- checker.cpp or checker.py: an output-checker problem, with out/ members for the public
  cases only and each tests/NN.ref as the private reference reference/NNNN.ref;
- interactor.cpp or interactor.py: an interactive problem, with input-only cases and the
  sample interactions from interaction/NN.txt;
- neither: the built-in comparator.

The source is packaged as validator/validator.<ext>. Each package is read back with the
importers' reader before the script reports success. See scripts/BUILD_PKG.readme.md for
the source layout.

Usage:
    uv run python scripts/build_pkg.py -o packages path/to/problem [more/problems ...]
    docker compose exec arena python scripts/build_pkg.py -o /data/packages /data/problems/rodovia
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

from shared.enumerations import ArenaEditorialReleasePolicy, StatementLanguage
from shared.services.custom_validator import packaged_validator_member
from shared.services.problem_package import PackageError, read_problem_package
from shared.services.problem_package.constants import (
    DEFAULT_MEMORY_LIMIT_KB,
    DEFAULT_OUTPUT_LIMIT_BYTES,
    DEFAULT_PIDS_LIMIT,
    DEFAULT_TIME_LIMIT_MS,
    FORMAT_VERSION,
    OUTPUT_CHECKER_FORMAT_VERSION,
)
from shared.services.sample_interactions import (
    MAX_SAMPLE_INTERACTIONS,
    InteractionParseError,
    build_interaction_files,
    parse_interaction_text,
)

IMAGE_EXTENSIONS = ("gif", "png", "jpg", "jpeg", "webp")
DEFAULT_CATEGORIES = ["ad-hoc"]
LEADING_LABEL = re.compile(r"^\s*Problema\s*:\s*", re.IGNORECASE)
RELEASE_POLICIES = tuple(policy.value for policy in ArenaEditorialReleasePolicy)
# Validator source extension -> language id, with the member name NOCA's importer expects.
VALIDATOR_LANGUAGES = {
    Path(packaged_validator_member(language)).suffix: language for language in ("gcc-cpp23", "python3")
}
# Every package is written as version 6, the version output checkers need and that the importers
# accept for all three strategies. The shared FORMAT_VERSION reaches 6 at the release that
# increments it; until then the larger of the two constants is 6.
PACKAGE_FORMAT_VERSION = max(FORMAT_VERSION, OUTPUT_CHECKER_FORMAT_VERSION)
# Validator source stem in the problem directory -> the package's validator_type.
VALIDATOR_STRATEGIES = {"checker": "checker", "interactor": "interactive"}


class BuildError(Exception):
    """A problem directory cannot be packaged."""


def sha(data: bytes) -> str:
    """Return the SHA-256 hex digest the package manifest records."""
    return hashlib.sha256(data).hexdigest()


def read_title(statement: bytes) -> str:
    """Return the first level-1 Markdown heading, minus any leading "Problema:" label."""
    for line in statement.decode("utf-8").splitlines():
        if line.startswith("# "):
            return LEADING_LABEL.sub("", line[2:]).strip()
    raise BuildError("statement.md has no '# ' heading to take the title from")


def collect_explanations(src: Path) -> tuple[dict[str, bytes], list[int]]:
    """Return the explanation members and the public case ordinals they mark.

    Explanations live in tests/explanation/; the top-level explanation/ folder is the older layout.
    """
    found: dict[int, Path] = {}
    for folder in (src / "explanation", src / "tests" / "explanation"):
        for path in folder.glob("*.txt"):
            found[int(path.stem)] = path
    ordinals = sorted(found)
    return {f"explanation/{n:04d}.txt": found[n].read_bytes() for n in ordinals}, ordinals


def collect_tests(src: Path, sample_ordinals: list[int], strategy: str) -> tuple[dict[str, bytes], list[bytes]]:
    """Return the test-case members and every expected output found in tests/.

    A standard problem needs an output for each case and packages all of them. A checker problem
    needs one only for the public cases and packages only theirs, because NOCA discards a secret
    case's output; tests/NN.ref files become reference/NNNN.ref. An interactive problem's cases are
    input-only. The expected outputs, packaged or not, size the automatic output limit.
    """
    tests = src / "tests"
    if not tests.is_dir():
        raise BuildError(f"{tests} not found")
    ordinals = sorted(int(path.stem) for path in tests.glob("*.in"))
    if not ordinals:
        raise BuildError(f"no .in files in {tests}")
    if strategy == "interactive":
        extra = sorted(path for pattern in ("*.out", "*.sol", "*.ref") for path in tests.glob(pattern))
        if extra:
            raise BuildError(f"{extra[0]}: interactive cases are input-only; remove the .out, .sol and .ref files")
        return {f"in/{n:04d}.in": path.read_bytes() for n, path in _inputs_by_ordinal(tests, ordinals)}, []
    checker = strategy == "checker"

    members: dict[str, bytes] = {}
    expected_outputs: list[bytes] = []
    for n in ordinals:
        stem = next(path for path in tests.glob("*.in") if int(path.stem) == n).stem
        expected = tests / f"{stem}.out"
        if not expected.exists():
            expected = tests / f"{stem}.sol"
        members[f"in/{n:04d}.in"] = (tests / f"{stem}.in").read_bytes()
        if expected.exists():
            expected_outputs.append(expected.read_bytes())
            if not checker or n in sample_ordinals:
                members[f"out/{n:04d}.out"] = expected_outputs[-1]
        elif not checker:
            raise BuildError(f"test case {stem} has no .out or .sol file")
        elif n in sample_ordinals:
            raise BuildError(f"public test case {stem} has no .out or .sol file; a checker sample needs one")

    references = sorted(tests.glob("*.ref"))
    if references and not checker:
        raise BuildError(f"{references[0]}: reference files need a checker.cpp or checker.py")
    for path in references:
        n = int(path.stem)
        if n not in ordinals:
            raise BuildError(f"{path}: reference without a matching .in")
        members[f"reference/{n:04d}.ref"] = path.read_bytes()
    return members, expected_outputs


def _inputs_by_ordinal(tests: Path, ordinals: list[int]) -> list[tuple[int, Path]]:
    """Pair each ordinal with its .in file, whatever its zero padding."""
    inputs = {int(path.stem): path for path in tests.glob("*.in")}
    return [(n, inputs[n]) for n in ordinals]


def find_validator(src: Path) -> tuple[str, Path | None]:
    """Return the strategy and validator source the directory selects.

    Returns:
        ``("checker", checker.<ext>)``, ``("interactive", interactor.<ext>)``, or
        ``("standard", None)`` when the directory has no validator source.

    Raises:
        BuildError: When the directory has more than one validator source.
    """
    found = [
        src / f"{stem}{extension}"
        for stem in VALIDATOR_STRATEGIES
        for extension in VALIDATOR_LANGUAGES
        if (src / f"{stem}{extension}").exists()
    ]
    if len(found) > 1:
        raise BuildError(f"{src}: keep only one of {', '.join(path.name for path in found)}")
    if not found:
        return "standard", None
    return VALIDATOR_STRATEGIES[found[0].stem], found[0]


def collect_interactions(src: Path, interactive: bool) -> dict[str, bytes]:
    """Return the interaction/ members built from interaction/NN.txt and interaction/explanation/NN.txt.

    Each NN.txt is a transcript in the authoring format of the admin pages: every line starts with
    "> " (the interactor speaking) or "< " (the contestant's program). The optional explanation
    with the same number renders below it. Transcripts are packaged in numeric order and numbered
    from 001, as NOCA's exports are.
    """
    folder = src / "interaction"
    transcripts = {int(path.stem): path for path in folder.glob("*.txt")}
    explanations = {int(path.stem): path for path in (folder / "explanation").glob("*.txt")}
    if not transcripts and not explanations:
        return {}
    if not interactive:
        raise BuildError(f"{folder}: sample interactions need an interactor.cpp or interactor.py")
    if len(transcripts) > MAX_SAMPLE_INTERACTIONS:
        raise BuildError(f"{folder}: at most {MAX_SAMPLE_INTERACTIONS} sample interactions, found {len(transcripts)}")
    for n, path in explanations.items():
        if n not in transcripts:
            raise BuildError(f"{path}: explanation without a matching interaction/{path.name}")

    pairs: list[tuple[dict[str, object], str | None]] = []
    for n in sorted(transcripts):
        try:
            transcript = parse_interaction_text(transcripts[n].read_text(encoding="utf-8"))
        except InteractionParseError as exc:
            raise BuildError(f"{transcripts[n]}: {exc}") from exc
        explanation = explanations[n].read_text(encoding="utf-8") if n in explanations else None
        pairs.append((transcript, explanation if explanation and explanation.strip() else None))
    return dict(build_interaction_files(pairs))


def read_categories(src: Path) -> list[str] | None:
    """Return the category names from categ.txt, one per line, or None when the file is absent."""
    path = src / "categ.txt"
    if not path.exists():
        return None
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name = line.strip()
        if name and name not in names:
            names.append(name)
    return names


def read_single_line(src: Path, filename: str) -> str | None:
    """Return the first non-empty line of an optional text file, or None when absent or empty."""
    path = src / filename
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            return line.strip()
    return None


def read_difficulty(src: Path) -> int | None:
    """Return difficulty.txt (0 to 10 scale) mapped to NOCA's 1 to 100 scale, or None when absent."""
    line = read_single_line(src, "difficulty.txt")
    if line is None:
        return None
    try:
        return difficulty(str(round(float(line.replace(",", ".")) * 10)))
    except (ValueError, argparse.ArgumentTypeError) as exc:
        raise BuildError(f"{src / 'difficulty.txt'}: expected a number from 0.1 to 10, got {line!r}") from exc


def read_release_policy(src: Path, override: str | None) -> str:
    """Return the editorial release policy: --release-policy, else release-policy.txt, else after_ac."""
    if override is not None:
        return override
    policy = read_single_line(src, "release-policy.txt") or ArenaEditorialReleasePolicy.AFTER_AC.value
    if policy not in RELEASE_POLICIES:
        raise BuildError(f"{src / 'release-policy.txt'}: expected one of {', '.join(RELEASE_POLICIES)}, got {policy!r}")
    return policy


def auto_output_limit(expected_outputs: list[bytes]) -> int:
    """Return 1.5x the largest expected output, never below the default limit."""
    largest = max((len(data) for data in expected_outputs), default=0)
    return max(DEFAULT_OUTPUT_LIMIT_BYTES, (3 * largest + 1) // 2)


def find_image(src: Path) -> Path | None:
    """Return the statement illustration image.<ext>, or None when the problem has none."""
    for extension in IMAGE_EXTENSIONS:
        found = sorted(src.glob(f"image.{extension}"))
        if found:
            return found[0]
    return None


def build(src: Path, out_dir: Path, args: argparse.Namespace) -> Path:
    """Write the package for one problem directory and return the ZIP path.

    Args:
        src: The problem directory.
        out_dir: Where the ZIP is written, created when missing.
        args: The parsed command-line options.

    Returns:
        The path of the written ZIP, named after the directory.

    Raises:
        BuildError: When the directory does not follow the expected layout.
    """
    src = src.resolve()
    if not src.is_dir():
        raise BuildError(f"{src} is not a directory")
    statement = src / "statement.md"
    if not statement.exists():
        raise BuildError(f"{statement} not found")

    members: dict[str, bytes] = {"statement.md": statement.read_bytes()}
    explanations, sample_ordinals = collect_explanations(src)
    strategy, validator = find_validator(src)
    interaction_members = collect_interactions(src, strategy == "interactive")
    test_members, expected_outputs = collect_tests(src, sample_ordinals, strategy)
    members.update(test_members)
    members.update(explanations)
    members.update(interaction_members)
    # An interactive problem shows sample interactions; its explanations stay with secret cases.
    public_ordinals = [] if strategy == "interactive" else sample_ordinals

    custom_validator = None
    if validator is not None:
        language_id = VALIDATOR_LANGUAGES[validator.suffix]
        source_file = packaged_validator_member(language_id)
        members[source_file] = validator.read_bytes()
        custom_validator = {"language_id": language_id, "source_file": source_file}

    image = find_image(src)
    if image is not None:
        members[image.name] = image.read_bytes()
    editorial = src / "editorial.md"
    editorial_bytes = editorial.read_bytes() if editorial.exists() else None
    categories = args.categories if args.categories is not None else read_categories(src) or DEFAULT_CATEGORIES
    if args.output_limit_in_bytes == "auto":
        output_limit = auto_output_limit(expected_outputs)
    else:
        output_limit = args.output_limit_in_bytes
    author = args.author if args.author is not None else read_single_line(src, "author.txt")

    problem: dict[str, Any] = {
        "format_version": PACKAGE_FORMAT_VERSION,
        "validator_type": strategy,
        "title": args.title or read_title(members["statement.md"]),
        "author": author,
        "notes": args.notes,
        "editorial": None
        if editorial_bytes is None
        else {
            "member": "editorial.md",
            "sha256": sha(editorial_bytes),
            "release_policy": read_release_policy(src, args.release_policy),
        },
        "source": args.source if args.source is not None else read_single_line(src, "source.txt"),
        "license": args.license if args.license is not None else read_single_line(src, "license.txt"),
        "color": args.color,
        # Without an author there is no name to show; display the source instead.
        "hide_author_show_source": author is None,
        "statement_language": args.statement_language,
        "expected_difficulty": args.expected_difficulty
        if args.expected_difficulty is not None
        else read_difficulty(src),
        "time_limit_ms": args.time_limit_ms,
        "memory_limit_kb": args.memory_limit_kb,
        "pids_limit": args.pids_limit,
        "output_limit_in_bytes": output_limit,
        "categories": categories,
        "collection": args.collection,
        "sample_testcases": public_ordinals,
        "image": image.name if image is not None else None,
        "image_caption": args.image_caption,
        "language_limits": {},
        "custom_validator": custom_validator,
        # The manifest covers every payload member except problem.json itself and
        # editorial.md, which declares its own digest above.
        "sha256": {name: sha(data) for name, data in sorted(members.items())},
    }

    if editorial_bytes is not None:
        members["editorial.md"] = editorial_bytes
    members["problem.json"] = json.dumps(problem, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"

    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{src.name}.zip"
    first = ["problem.json", "statement.md", "editorial.md"]
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in [n for n in first if n in members] + sorted(set(members) - set(first)):
            archive.writestr(name, members[name])

    cases = sum(1 for name in members if name.startswith("in/"))
    references = sum(1 for name in members if name.startswith("reference/"))
    interactions = sum(1 for name in members if name.endswith(".interaction"))
    validator_note = {
        "standard": "",
        "checker": f"checker={validator.name if validator else ''} references={references}  ",
        "interactive": f"interactor={validator.name if validator else ''} interactions={interactions}  ",
    }[strategy]
    print(
        f"{zip_path}  title={problem['title']!r}  cases={cases}  {validator_note}"
        f"samples={public_ordinals}  editorial={'yes' if editorial_bytes else 'no'}  "
        f"image={problem['image'] or '-'}  categories={categories}  output_limit={output_limit}  "
        f"size={zip_path.stat().st_size}"
    )
    return zip_path


def validate(zip_path: Path) -> None:
    """Read the package back with the importers' reader and print its warnings.

    Args:
        zip_path: The package just written.

    Raises:
        BuildError: When the reader refuses the package.
    """
    try:
        with read_problem_package(zip_path) as staged:
            for warning in staged.package.warnings:
                print(f"  warning [{warning.code}]: {warning.message}")
    except PackageError as exc:
        raise BuildError(f"{zip_path}: the package reader refused it: {exc}") from exc


def output_limit_value(value: str) -> int | str:
    """Parse --output-limit: a positive byte count or 'auto'."""
    if value.strip().lower() == "auto":
        return "auto"
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer or 'auto', got {value}")
    return number


def difficulty(value: str) -> int:
    """Parse an expected difficulty on NOCA's 1 to 100 scale."""
    number = int(value)
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to 100, got {value}")
    return number


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directories", nargs="+", type=Path, help="problem directories to package")
    parser.add_argument(
        "-o", "--out", type=Path, default=Path("packages"), help="output directory (default: ./packages)"
    )
    parser.add_argument("--title", help="override the title taken from the statement heading")
    parser.add_argument(
        "--categories",
        default=None,
        type=lambda value: [item.strip() for item in value.split(",") if item.strip()],
        help="comma-separated category names; overrides categ.txt (default: categ.txt, else ad-hoc)",
    )
    parser.add_argument("--author", default=None)
    parser.add_argument("--notes", default=None)
    parser.add_argument("--source", default=None)
    parser.add_argument("--license", default=None)
    parser.add_argument("--color", default=None, help="balloon color as #rrggbb")
    parser.add_argument("--image-caption", default=None)
    parser.add_argument("--collection", default=None, help="slug of the Arena collection the problem is filed under")
    parser.add_argument(
        "--expected-difficulty",
        type=difficulty,
        default=None,
        metavar="1..100",
        help="author's expected difficulty on the internal rating scale (Arena only); "
        "overrides difficulty.txt (default: 10x the value in difficulty.txt, else empty)",
    )
    parser.add_argument(
        "--statement-language", default=StatementLanguage.PT.value, choices=[item.value for item in StatementLanguage]
    )
    parser.add_argument(
        "--release-policy",
        default=None,
        choices=RELEASE_POLICIES,
        help="when the editorial becomes visible; overrides release-policy.txt (default: release-policy.txt, "
        "else after_ac)",
    )
    parser.add_argument("--time-limit-ms", type=int, default=DEFAULT_TIME_LIMIT_MS)
    parser.add_argument("--memory-limit-kb", type=int, default=DEFAULT_MEMORY_LIMIT_KB)
    parser.add_argument("--pids-limit", type=int, default=DEFAULT_PIDS_LIMIT)
    parser.add_argument(
        "--output-limit-in-bytes",
        "--output-limit",
        type=output_limit_value,
        default=DEFAULT_OUTPUT_LIMIT_BYTES,
        metavar="BYTES|auto",
        help="max stdout bytes, or 'auto' for 1.5x the largest expected output "
        f"(at least {DEFAULT_OUTPUT_LIMIT_BYTES}; default: {DEFAULT_OUTPUT_LIMIT_BYTES})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Package every given directory, stopping at the first one that fails.

    Args:
        argv: Command-line arguments, defaulting to ``sys.argv[1:]``.

    Returns:
        The process exit code: 0 when every package was written and read back, 1 otherwise.
    """
    args = parse_args(argv)
    try:
        for directory in args.directories:
            validate(build(directory, args.out.resolve(), args))
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
