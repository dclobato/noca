#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Split a POSIX shell script into the steps a person would type one by one.

:func:`split_steps` cuts a script at ``&&``, ``;``, and newlines -- but only
where the shell itself would see a separator between two commands. It does not
cut inside quotes, inside ``$(...)``, ``(...)``, or backticks, or inside a
compound command (``if ... fi``, ``for``/``while``/``until ... done``,
``case ... esac``, ``{ ... }``), so ``if grep -q x f; then exit 1; fi`` stays
one step. ``||`` and ``|`` never split: a fallback or a pipeline belongs to the
command it follows.

This is a lexer for presentation, not a shell parser: it recognizes the
constructs above and otherwise keeps text verbatim, so anything it does not
understand stays inside a step rather than being cut.
"""

from __future__ import annotations

# Words that open a compound command when they start a command, and the words
# that close them.
_OPENERS = frozenset({"if", "for", "while", "until", "case", "{"})
_CLOSERS = frozenset({"fi", "done", "esac", "}"})

# Words after which the next word starts a command again.
_COMMAND_PREFIXES = _OPENERS | frozenset({"then", "do", "else", "elif", "!"})

_WORD_BREAKS = frozenset(" \t\n;&|()<>")


def split_steps(script: str) -> list[str]:
    """Return the top-level steps of ``script``, each stripped, empty ones dropped.

    Args:
        script: The script text, as passed to ``sh -c``.

    Returns:
        The steps in order.
    """
    steps: list[str] = []
    current: list[str] = []
    contexts: list[str] = []  # open quotes and substitutions, innermost last
    compound_depth = 0
    word: list[str] = []
    command_start = True

    def end_word() -> None:
        nonlocal compound_depth, command_start
        if not word:
            return
        text = "".join(word)
        word.clear()
        if command_start and text in _OPENERS:
            compound_depth += 1
        elif text in _CLOSERS and compound_depth > 0:
            compound_depth -= 1
        command_start = text in _COMMAND_PREFIXES

    def end_step() -> None:
        step = "".join(current).strip()
        current.clear()
        if step:
            steps.append(step)

    index = 0
    while index < len(script):
        char = script[index]
        pair = script[index : index + 2]
        top = contexts[-1] if contexts else None

        if top == "'":
            current.append(char)
            if char == "'":
                contexts.pop()
            index += 1
            continue
        if char == "\\" and index + 1 < len(script):
            current.append(pair)
            if top is None:
                word.append(pair)
            index += 2
            continue
        if top in ('"', "`"):
            if char == top:
                contexts.pop()
            elif pair == "$(":
                contexts.append("$(")
                current.append(pair)
                index += 2
                continue
            elif top == '"' and char == "`":
                contexts.append("`")
            current.append(char)
            index += 1
            continue

        # Unquoted: at the top level or inside $( ) / ( ).
        if char in ("'", '"', "`"):
            contexts.append(char)
            if top is None:
                word.append(char)
            current.append(char)
            index += 1
            continue
        if pair == "$(":
            contexts.append("$(")
            if top is None:
                word.append(pair)
            current.append(pair)
            index += 2
            continue
        if char == "(":
            if top is None:
                end_word()
            contexts.append("(")
            current.append(char)
            index += 1
            continue
        if char == ")" and top in ("$(", "("):
            contexts.pop()
            current.append(char)
            index += 1
            continue
        if top is not None:
            current.append(char)
            index += 1
            continue

        # Top level, unquoted.
        if char in _WORD_BREAKS:
            end_word()
        else:
            word.append(char)
        separator = "&&" if pair == "&&" else char if char in ";\n" and pair != ";;" else None
        if separator is not None:
            command_start = True
            if compound_depth == 0:
                end_step()
            else:
                current.append(separator)
            index += len(separator)
            continue
        if pair in ("||", ";;"):
            command_start = True
            current.append(pair)
            index += 2
            continue
        if char == "|":
            command_start = True
        current.append(char)
        index += 1

    end_word()
    end_step()
    return steps
