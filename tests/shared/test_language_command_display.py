#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Neutral, contestant-facing display of registry compile/run commands (#269).

Contract: the printed command is the judge's command and runs as printed from
the directory holding the source file. Sandbox paths print relative to the
directory each step runs in (a ``cd`` in a script moves it), executables print
by name, a sandbox binary runs as ``./name``, flags are kept verbatim, and a
``sh -c`` script prints every step -- setup included, because later steps
depend on what it creates.
"""

from __future__ import annotations

import pytest

from shared.language_configs import default_language_registry
from shared.services.language_command_display import display_command

REGISTRY = default_language_registry()


def test_native_compile_keeps_flags_and_drops_sandbox_paths() -> None:
    assert display_command(REGISTRY["gcc-c17"].compile_cmd) == [
        "gcc -std=gnu17 -O2 -D_GNU_SOURCE -o solution source.c -lm"
    ]


def test_cpp_compile_keeps_gnu_dialect() -> None:
    """Keep the GNU C++ dialect in the contestant-facing command."""
    assert display_command(REGISTRY["gcc-cpp23"].compile_cmd) == ["g++ -std=gnu++23 -O2 -o solution source.cpp"]


def test_sandbox_binary_runs_as_dot_slash() -> None:
    assert display_command(REGISTRY["gcc-cpp23"].run_cmd, run=True) == ["./solution"]


def test_absolute_interpreter_prints_by_name() -> None:
    assert display_command(REGISTRY["python3"].run_cmd, run=True) == ["python3 -u source.py"]


def test_flag_glued_to_a_sandbox_path_keeps_its_prefix() -> None:
    assert display_command(REGISTRY["fpc-pascal"].compile_cmd) == ["fpc -O2 -osolution source.pas"]


def test_shell_wrapper_prints_each_step() -> None:
    assert display_command(REGISTRY["java"].compile_cmd) == [
        "javac -encoding UTF-8 -d . Main.java",
        "jar cfe solution.jar Main -C . .",
    ]


def test_setup_steps_a_later_step_depends_on_are_kept() -> None:
    """The review's case: C# publishes with a NuGet.Config its own script writes."""
    lines = display_command(REGISTRY["c-sharp"].compile_cmd)

    config = next(index for index, line in enumerate(lines) if line.endswith("> NuGet.Config"))
    publish = next(index for index, line in enumerate(lines) if line.startswith("dotnet publish"))
    assert config < publish
    assert "--configfile NuGet.Config" in lines[publish]


def test_paths_follow_a_cd_inside_the_script() -> None:
    """The review's case: Swift builds from a Package.swift written before ``cd pkg``."""
    lines = display_command(REGISTRY["swift"].compile_cmd)

    assert any(line.endswith("> pkg/Package.swift") for line in lines)
    assert lines.index("cd pkg") < next(i for i, line in enumerate(lines) if line.startswith("swift build"))
    assert lines[-2].endswith(" ../solution")
    assert display_command(REGISTRY["scala"].compile_cmd)[-2] == "jar cfe ../solution.jar Main -C . ."


@pytest.mark.parametrize("language_id", ["swift", "scala"])
def test_compile_ends_in_the_source_directory(language_id: str) -> None:
    """The review's case: compile, then run, pasted into one shell."""
    lines = display_command(REGISTRY[language_id].compile_cmd)

    assert lines[-1] == "cd .."


@pytest.mark.parametrize("language_id", sorted(REGISTRY))
def test_every_printed_command_leaves_the_shell_where_it_started(language_id: str) -> None:
    config = REGISTRY[language_id]
    for command, run in ((config.compile_cmd, False), (config.run_cmd, True)):
        depth = 0
        for line in display_command(command, run=run):
            if line.startswith("cd "):
                target = line.removeprefix("cd ")
                depth += -target.count("..") if target.startswith("..") else target.count("/") + 1
        assert depth == 0, f"{language_id}: {display_command(command, run=run)}"


def test_shell_syntax_survives() -> None:
    lines = display_command(REGISTRY["c-sharp"].run_cmd, run=True)
    assert lines[-1] == "exec dotnet csharp-run/solution.dll"
    assert display_command(REGISTRY["swift"].compile_cmd)[4] == (
        'swift build -c release --swift-sdk "$(uname -m)-swift-linux-musl" --product solution'
    )


def test_no_compile_step_prints_nothing() -> None:
    assert display_command(None) == []


@pytest.mark.parametrize("language_id", sorted(REGISTRY))
def test_no_seeded_language_leaks_the_sandbox(language_id: str) -> None:
    config = REGISTRY[language_id]
    lines = [*display_command(config.compile_cmd), *display_command(config.run_cmd, run=True)]
    assert lines, language_id
    assert not any("/sandbox" in line for line in lines), lines


def _script(text: str) -> list[str]:
    return display_command(["sh", "-c", text])


def test_steps_split_on_semicolons_and_track_cd_inside_them() -> None:
    assert _script("cd /sandbox/build; make -C /sandbox/src && cp /sandbox/build/out /sandbox/solution") == [
        "cd build",
        "make -C ../src",
        "cp out ../solution",
        "cd ..",
    ]


def test_quoted_separators_do_not_split() -> None:
    assert _script("echo 'a && b; c' > /sandbox/log && gcc -o /sandbox/solution /sandbox/source.c") == [
        "echo 'a && b; c' > log",
        "gcc -o solution source.c",
    ]


def test_pushd_and_popd_are_followed() -> None:
    assert _script("pushd /sandbox/pkg && build -o /sandbox/solution && popd && strip /sandbox/solution") == [
        "pushd pkg",
        "build -o ../solution",
        "popd",
        "strip solution",
    ]


@pytest.mark.parametrize("cd", ['cd "$(mktemp -d)"', "cd -", "cd", "cd /tmp", "cd ~/x"])
def test_an_unknowable_directory_wraps_the_script_in_a_subshell(cd: str) -> None:
    lines = _script(f"mkdir -p /sandbox/out && {cd} && make && cp a /sandbox/solution")

    assert lines[0] == "(" and lines[-1] == ")"
    assert lines[1:3] == ["mkdir -p out", cd]
    assert "cd .." not in lines
