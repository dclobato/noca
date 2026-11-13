#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Author and check problem template overrides before Web and Arena read them.

Both processes refuse to start on an invalid override tree. This script runs the
same check ahead of time, and exports the packaged defaults as a starting point.

Usage -- the root comes first, every option after it::

    uv run python scripts/validate_problem_templates.py <root> [options]

`--export` takes an optional list of keys, so an option placed before the root
would swallow it as a key name.

Operations (the default is to validate the tree)::

    --list                 template keys (<kind>.<language>) and their file names
    --export [KEY ...]     write packaged defaults into <root>, each starting with
                           the baseline marker that later flags it as stale
    --force                let --export overwrite files that already exist

Exit codes: 0 when the requested operation succeeded and the tree is valid,
1 otherwise. Stale baseline markers are warnings and do not fail the run.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

# Running this file by path puts `scripts/` first on `sys.path`; the repository
# root goes first so no directory under `scripts/` can shadow a workspace package.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.services.problem_templates import (  # noqa: E402
    ALL_TEMPLATE_KEYS,
    FilesystemProblemTemplateSource,
    ProblemTemplateKey,
    baseline_marker,
    packaged_template,
    validate_override_tree,
)


def main(argv: list[str] | None = None) -> int:
    """Run the requested operation and validate the tree.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv``.

    Returns:
        The process exit code.
    """
    args = _parse_args(argv)
    root: Path = args.root
    if args.list:
        for key in ALL_TEMPLATE_KEYS:
            print(f"{key}\t{key.filename}")
        return 0
    if args.export is not None:
        try:
            selected = _selected(args.export)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if _export(root, selected, force=args.force) != 0:
            return 1
    return _validate(root)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", 1)[0] if __doc__ else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("root", type=Path, help="override directory (NOCA_PROBLEM_TEMPLATE_OVERRIDE_DIR)")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--list", action="store_true", help="list template keys")
    operation.add_argument("--export", nargs="*", metavar="KEY", help="export packaged defaults (all when no key)")
    parser.add_argument("--force", action="store_true", help="let --export overwrite existing files")
    return parser.parse_args(argv)


def _selected(keys: Sequence[str]) -> list[ProblemTemplateKey]:
    """Resolve key names to catalogue keys; no names selects every template.

    Raises:
        ValueError: If a name is not a catalogue key.
    """
    if not keys:
        return list(ALL_TEMPLATE_KEYS)
    by_name = {str(key): key for key in ALL_TEMPLATE_KEYS}
    unknown = [name for name in keys if name not in by_name]
    if unknown:
        raise ValueError(f"unknown template key(s): {', '.join(unknown)}; see --list")
    return [by_name[name] for name in keys]


def _export(root: Path, keys: Sequence[ProblemTemplateKey], *, force: bool) -> int:
    """Write the packaged defaults of ``keys`` into ``root``.

    Returns:
        0 when every file was written, 1 when any was skipped or failed.
    """
    status = 0
    root.mkdir(parents=True, exist_ok=True)
    for key in keys:
        target = root / key.filename
        if target.exists() and not force:
            print(f"skip: {target.name} exists (use --force to overwrite)", file=sys.stderr)
            status = 1
            continue
        text = packaged_template(key).text
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_text(f"{baseline_marker(key)}\n{text}", encoding="utf-8")
        temporary.replace(target)
        print(f"exported: {target.name}")
    return status


def _validate(root: Path) -> int:
    """Validate every file in ``root`` and report stale baselines.

    Returns:
        0 when the tree is fit to start from, 1 otherwise.
    """
    if not root.is_dir():
        print(f"error: {root} is not a directory", file=sys.stderr)
        return 1
    problems = validate_override_tree(root)
    for problem in problems:
        print(f"invalid: {problem}", file=sys.stderr)
    if problems:
        return 1
    source = FilesystemProblemTemplateSource(root)
    for key in ALL_TEMPLATE_KEYS:
        source.get(key)
    for state in source.describe():
        if state.stale:
            print(f"warning: {state.path.name} was written from an older packaged default; review it")
    active = sum(1 for state in source.describe() if state.active)
    print(f"ok: {active} override(s) valid in {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
