#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Contestant-facing rendering of a language's compile and run commands.

The registry stores the exact argv the judge containers execute: absolute
interpreter paths, ``/sandbox/...`` locations, and for some toolchains a
``sh -c`` script that also writes config files or unpacks archives.

:func:`display_command` produces a *neutral* form that is still the judge's
command and still runs as printed from the directory holding the source
file: executables by name, sandbox paths relative to that directory, and a
``sh -c`` script shown step by step. Every step is kept -- the setup ones
included -- because a later step may depend on what an earlier one created
(Swift builds from a ``Package.swift`` its script writes; C# publishes with a
``NuGet.Config`` its script writes). Flags are kept verbatim.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Sequence

from shared.language_configs import SANDBOX_DIR
from shared.services.shell_steps import split_steps

_SHELLS = frozenset({"sh", "/bin/sh", "bash", "/bin/bash"})

# A sandbox path inside shell text, up to the next whitespace, quote, or shell
# metacharacter.
_SANDBOX_IN_SCRIPT = re.compile(re.escape(SANDBOX_DIR) + r"(/[^\s'\"`;&|<>()$]*)?")

# An absolute path to an executable in a ``bin`` directory, inside shell text.
_BIN_PATH_IN_SCRIPT = re.compile(r"(?<![\w./-])/(?:[\w.+-]+/)*bin/(?=[\w.+-])")


def _relative(sandbox_path: str) -> str:
    """Return a sandbox path relative to the sandbox, or ``.`` for the sandbox itself."""
    rest = sandbox_path[len(SANDBOX_DIR) :].lstrip("/")
    return rest or "."


def _neutral_token(token: str) -> str:
    """Rewrite a sandbox path inside one argv token, keeping any flag prefix."""
    index = token.find(SANDBOX_DIR)
    if index < 0:
        return token
    # Keep a flag prefix such as FPC's ``-o/sandbox/solution``.
    return token[:index] + _relative(token[index:])


def _neutral_argv(argv: Sequence[str], *, run: bool) -> list[str]:
    """Return ``argv`` with neutral paths; ``run`` marks the program being executed."""
    if not argv:
        return []
    head, *rest = argv
    if head.startswith(f"{SANDBOX_DIR}/"):
        executable = "./" + _relative(head) if run else _relative(head)
    elif head.startswith("/"):
        executable = head.rsplit("/", 1)[-1]
    else:
        executable = head
    return [executable, *(_neutral_token(token) for token in rest)]


def _is_literal_directory(target: str) -> bool:
    """Return whether a ``cd`` target is a plain relative path known before running."""
    return bool(target) and not target.startswith(("/", "~", "-")) and not any(c in target for c in "$`*?[")


def _next_directory(tokens: list[str], cwd: str | None, stack: list[str | None]) -> tuple[bool, str | None]:
    """Apply one step's directory change, if it makes one.

    Args:
        tokens: The step's words.
        cwd: The directory the step runs in, relative to the script start, or
            ``None`` once it can no longer be known.
        stack: The ``pushd`` stack, updated in place.

    Returns:
        ``(changed, new_cwd)``; ``new_cwd`` is ``None`` when the new directory
        cannot be known from the script text.
    """
    if not tokens or tokens[0] not in ("cd", "pushd", "popd"):
        return False, cwd
    if tokens[0] == "popd":
        return True, stack.pop() if len(tokens) == 1 and stack else None
    if tokens[0] == "pushd":
        stack.append(cwd)
    if len(tokens) != 2 or cwd is None or not _is_literal_directory(tokens[1]):
        return True, None
    return True, posixpath.normpath(posixpath.join(cwd, tokens[1]))


def _script_lines(script: str) -> list[str]:
    """Return a ``sh -c`` script's steps with neutral paths.

    Steps are split where the shell separates commands (see
    :func:`shared.services.shell_steps.split_steps`). Sandbox paths are
    rewritten relative to the directory each step runs in, which ``cd``,
    ``pushd``, and ``popd`` change: after ``cd pkg``, the sandbox's
    ``solution`` is ``../solution``. A script that ends in another directory
    gets a final ``cd`` back, so the next printed command starts where the
    source file is. When a step moves to a directory the text cannot tell
    (``cd "$(mktemp -d)"``, ``cd -``), later paths stay relative to the last
    known directory and the whole script is wrapped in a ``( ... )`` subshell,
    which returns to the start whatever happened inside. Shell syntax --
    quoting, redirections, command substitutions -- is left intact.
    """
    lines: list[str] = []
    cwd: str | None = "."
    known = "."  # the last directory the text could tell
    stack: list[str | None] = []
    lost = False
    for raw in split_steps(script):

        def relative_to_cwd(match: re.Match[str], start: str = known) -> str:
            return posixpath.relpath(_relative(match.group(0)), start)

        step = _BIN_PATH_IN_SCRIPT.sub("", _SANDBOX_IN_SCRIPT.sub(relative_to_cwd, raw)).strip()
        if not step:
            continue
        lines.append(step)
        try:
            tokens = shlex.split(step)
        except ValueError:
            continue
        changed, cwd = _next_directory(tokens, cwd, stack)
        if not changed:
            continue
        if cwd is None:
            lost = True
        else:
            known = cwd
    if lost:
        # The judge runs each command in a process of its own; a subshell gives
        # a contestant pasting into one shell the same guarantee.
        return ["(", *lines, ")"]
    # The judge runs each command in a process of its own, so a `cd` dies with
    # it; a contestant pasting compile and then run into one shell would stay
    # inside it. End where the script started, where the run command expects.
    if cwd not in (".", None):
        lines.append(f"cd {posixpath.relpath('.', cwd)}")
    return lines


def display_command(argv: Sequence[str] | None, *, run: bool = False) -> list[str]:
    """Return the neutral, contestant-facing lines for one stored command.

    Args:
        argv: The command exactly as stored in the language registry, or
            ``None`` for a language without a compile step.
        run: Whether this is the run command (a sandbox binary is then shown as
            ``./name``).

    Returns:
        One line per step, in order; empty when there is nothing to show. A
        ``sh -c`` script yields one line per top-level step, each kept as
        shell text so redirections and quoting survive.
    """
    if not argv:
        return []
    if len(argv) == 3 and argv[0] in _SHELLS and argv[1] == "-c":
        return _script_lines(argv[2])
    return [shlex.join(_neutral_argv(argv, run=run))]
