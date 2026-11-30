#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""How the engine runs Dolos: containment, cleanup, and typed failures."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from similarity.engine.dolos_runner import input_file_name, probe_version, resolve_executable, run_dolos
from similarity.engine.errors import (
    DolosOutputError,
    DolosProcessError,
    DolosTimeoutError,
    DolosUnavailableError,
    InvalidInputError,
)
from tests.similarity.conftest import FakeDolos

SECRET = "SECRET_SOURCE_MARKER"
SOURCES = [f"alpha beta gamma {SECRET}", "alpha beta gamma delta", "one two three four"]


@pytest.fixture
def private_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the engine's temporary directories at an empty, inspectable place."""
    root = tmp_path / "engine-tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _process_is_gone(pid: int) -> bool:
    """Report whether a process has exited and been reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError, ProcessLookupError:
        # The process was reaped between the signal probe and the read:
        # opening a vanished pid fails with ENOENT, reading one with ESRCH.
        return True


async def _wait_for_call(fake_dolos: FakeDolos) -> dict[str, object]:
    """Wait until the fake has been started and return what it recorded."""
    for _ in range(200):
        calls = fake_dolos.calls()
        if calls:
            return calls[0]
        await asyncio.sleep(0.05)
    raise AssertionError("the fake Dolos was never started")


async def test_a_run_returns_the_validated_report(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Scores come back keyed by the internal name of each source's position."""
    report = await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert report.score(input_file_name(0), input_file_name(1)) == pytest.approx(3 / 5)
    assert report.score(input_file_name(0), input_file_name(2)) == 0.0
    assert set(report.kgram_counts) == {input_file_name(index) for index in range(3)}


async def test_nothing_from_a_source_reaches_the_command_line(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Dolos is given fixed options and made-up file names, as separate arguments."""
    await run_dolos(fake_dolos.executable, "c-sharp", SOURCES, 30)

    (call,) = fake_dolos.calls()
    assert call["argv"] == [
        "run",
        "--language",
        "c-sharp",
        "--output-format",
        "csv",
        "--output-destination",
        "report",
        "--kgram-length",
        "23",
        "--kgrams-in-window",
        "17",
        "s000000.src",
        "s000001.src",
        "s000002.src",
    ]
    assert SECRET not in " ".join(call["argv"])
    assert SECRET not in call["cwd"]


async def test_no_corpus_dependent_option_is_ever_passed(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Template files and fingerprint-frequency limits would make a score depend on its neighbours."""
    await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    (call,) = fake_dolos.calls()
    forbidden = {"-m", "-M", "-i", "-S", "-L", "-C", "-s"}
    long_forms = ("--max-fingerprint", "--ignore", "--min-", "--limit-results", "--include-comments")
    assert not forbidden & set(call["argv"])
    assert not [argument for argument in call["argv"] if argument.startswith(long_forms)]


async def test_sources_are_written_to_a_private_directory(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Only the owner can enter it, and it holds nothing but the internal files."""
    await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    (call,) = fake_dolos.calls()
    assert call["cwd_mode"] == 0o700
    assert Path(call["cwd"]).parent == private_tmp
    assert call["listing"] == ["s000000.src", "s000001.src", "s000002.src"]
    assert call["sources"]["s000000.src"] == SOURCES[0]


async def test_the_directory_is_removed_after_success(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """No source or report outlives the run."""
    await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert list(private_tmp.iterdir()) == []


async def test_a_non_zero_exit_is_a_typed_failure_and_cleans_up(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """A parser that cannot load exits non-zero like any other Dolos error."""
    fake_dolos.configure(exit=1)

    with pytest.raises(DolosProcessError, match="status 1 for 3 python sources"):
        await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert list(private_tmp.iterdir()) == []


async def test_what_dolos_prints_never_reaches_an_error(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Even a Dolos that echoes sources cannot leak one through the engine."""
    fake_dolos.configure(exit=3, echo_sources=True)

    with pytest.raises(DolosProcessError) as failure:
        await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert SECRET not in str(failure.value)
    assert SECRET not in repr(failure.value.__cause__)


async def test_a_malformed_report_is_a_typed_failure_and_cleans_up(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """A report that does not cover every source is refused, and nothing is left behind."""
    fake_dolos.configure(drop_last_file=True)

    with pytest.raises(DolosOutputError, match="does not cover every input file"):
        await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert list(private_tmp.iterdir()) == []


async def test_a_timeout_kills_dolos_and_cleans_up(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """The caller's limit is enforced: the process dies and the directory goes."""
    fake_dolos.configure(hang=True)

    with pytest.raises(DolosTimeoutError, match="within 1 seconds"):
        await run_dolos(fake_dolos.executable, "python", SOURCES, 1)

    (call,) = fake_dolos.calls()
    assert _process_is_gone(call["pid"])
    assert list(private_tmp.iterdir()) == []


async def test_cancellation_kills_dolos_and_cleans_up(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Cancelling the analysis leaves neither a process nor a file, and stays a cancellation."""
    fake_dolos.configure(hang=True)
    task = asyncio.create_task(run_dolos(fake_dolos.executable, "python", SOURCES, 60))
    call = await _wait_for_call(fake_dolos)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _process_is_gone(call["pid"])
    assert list(private_tmp.iterdir()) == []


async def _orphan_is_gone(fake_dolos: FakeDolos) -> bool:
    """Report whether the child the fake left behind died; it is reaped by init, not by us."""
    pid = fake_dolos.orphan_pid()
    assert pid is not None, "the fake Dolos never left a child behind"
    for _ in range(100):
        if _process_is_gone(pid):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_timeout_kills_a_descendant_that_outlives_dolos(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """Dolos exiting is not the end of the run while a child still holds its output."""
    fake_dolos.configure(orphan="holding")

    with pytest.raises(DolosTimeoutError):
        await run_dolos(fake_dolos.executable, "python", SOURCES, 2)

    assert await _orphan_is_gone(fake_dolos)
    assert list(private_tmp.iterdir()) == []


async def test_cancellation_kills_a_descendant_that_outlives_dolos(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """The same descendant dies when the analysis is cancelled instead."""
    fake_dolos.configure(orphan="holding")
    task = asyncio.create_task(run_dolos(fake_dolos.executable, "python", SOURCES, 60))
    for _ in range(200):
        if fake_dolos.orphan_pid() is not None:
            break
        await asyncio.sleep(0.05)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _orphan_is_gone(fake_dolos)
    assert list(private_tmp.iterdir()) == []


async def test_a_descendant_left_by_a_successful_run_is_killed(fake_dolos: FakeDolos, private_tmp: Path) -> None:
    """A run that returns a report leaves no process behind either."""
    fake_dolos.configure(orphan="silent")

    report = await run_dolos(fake_dolos.executable, "python", SOURCES, 30)

    assert set(report.kgram_counts) == {input_file_name(index) for index in range(3)}
    assert await _orphan_is_gone(fake_dolos)


async def test_a_relative_path_is_resolved_before_the_working_directory_changes(
    fake_dolos: FakeDolos, private_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dolos runs in its temporary directory, where ``./dolos`` would name nothing."""
    monkeypatch.chdir(Path(fake_dolos.executable).parent)

    assert await probe_version("./dolos") == "2.9.3"
    report = await run_dolos("./dolos", "python", SOURCES, 30)

    assert report.score(input_file_name(0), input_file_name(1)) == pytest.approx(3 / 5)


def test_a_bare_name_is_resolved_on_the_path(fake_dolos: FakeDolos, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative ``PATH`` entry is pinned down as well."""
    monkeypatch.chdir(Path(fake_dolos.executable).parent.parent)
    monkeypatch.setenv("PATH", "fake-dolos")

    assert resolve_executable("dolos") == fake_dolos.executable


def test_a_bare_name_missing_from_the_path_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is started, and nothing is guessed."""
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(DolosUnavailableError, match="could not be found"):
        resolve_executable("dolos")


async def test_a_missing_executable_is_unavailable(tmp_path: Path, private_tmp: Path) -> None:
    """An absent binary is its own failure, distinct from a failing analysis."""
    with pytest.raises(DolosUnavailableError, match="could not be started"):
        await run_dolos(str(tmp_path / "no-such-dolos"), "python", SOURCES, 30)

    assert list(private_tmp.iterdir()) == []


async def test_fewer_than_two_sources_is_refused_before_dolos_runs(fake_dolos: FakeDolos) -> None:
    """Dolos rejects a single input file; the engine never asks."""
    with pytest.raises(InvalidInputError, match="at least two"):
        await run_dolos(fake_dolos.executable, "python", SOURCES[:1], 30)

    assert fake_dolos.calls() == []


async def test_the_validated_version_is_accepted(fake_dolos: FakeDolos) -> None:
    """The version line is found among the Node and Tree-sitter lines."""
    assert await probe_version(fake_dolos.executable) == "2.9.3"


@pytest.mark.parametrize("output", ["Dolos v2.9.4", "Dolos v3.0.0", "Dolos v2.9.30"])
async def test_any_other_version_is_unavailable(fake_dolos: FakeDolos, output: str) -> None:
    """An upgrade must be validated before the engine will use it."""
    fake_dolos.configure(version_output=output)

    with pytest.raises(DolosUnavailableError, match="validated for 2.9.3"):
        await probe_version(fake_dolos.executable)


@pytest.mark.parametrize("scenario", [{"version_output": "command not found"}, {"version_exit": 2}])
async def test_an_executable_that_reports_no_version_is_unavailable(
    fake_dolos: FakeDolos, scenario: dict[str, object]
) -> None:
    """Something else named dolos is not Dolos."""
    fake_dolos.configure(**scenario)

    with pytest.raises(DolosUnavailableError, match="did not report its version"):
        await probe_version(fake_dolos.executable)
