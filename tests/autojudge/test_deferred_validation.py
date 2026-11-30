#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Runs validated by an output checker: no comparison, only the last output (#381)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from autojudge import runner
from autojudge.languages import STDERR_PATH
from autojudge.repetitions import _run_repeated_test_case
from autojudge.runtime_utils import is_recoverable_isolate_runtime_error
from autojudge.types import ProblemLimits, RecoverableIsolateError, RunResult
from shared.enumerations import Verdict
from shared.language_registry import default_language_registry

_LIMITS = ProblemLimits(
    time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=4096, repetitions=3
)


async def _repeat(monkeypatch: pytest.MonkeyPatch, outputs: list[bytes]) -> Any:
    remaining = list(outputs)

    async def run(**kwargs: Any) -> RunResult:
        assert kwargs["expected_output"] is None
        output = remaining.pop(0)
        return RunResult(
            verdict=Verdict.AC, wall_time_ms=1, output_bytes=len(output), stdout_excerpt=output, captured_stdout=output
        )

    monkeypatch.setattr("autojudge.repetitions.run_test_case", AsyncMock(side_effect=run))
    return await _run_repeated_test_case(
        container_id="c",
        language=Mock(),
        limits=_LIMITS,
        artifact_data=b"a",
        input_data=b"i",
        expected_output=None,
        docker_client=Mock(),
        executor=Mock(),
    )


async def test_only_the_last_repetition_reaches_the_checker(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _repeat(monkeypatch, [b"first\n", b"second\n", b"third\n"])

    assert result.verdict is Verdict.AC
    assert result.captured_stdout == b"third\n"
    assert result.peak_output_bytes == len(b"second\n")  # peaks still span every repetition


async def test_an_empty_last_output_stays_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _repeat(monkeypatch, [b"something", b"else", b""])

    assert result.captured_stdout == b""


class _Box:
    """Patches the sandbox steps of ``run_test_case`` for one clean run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, stdout: bytes | Exception) -> None:
        self.compared = Mock(side_effect=AssertionError("a checker case must never be compared"))
        monkeypatch.setattr(runner, "compare_output", self.compared)
        monkeypatch.setattr(runner, "_put_bytes", lambda *args: None)
        monkeypatch.setattr(runner, "_sync_reset_run_artifacts", lambda container: None)
        monkeypatch.setattr(runner, "_sync_isolate_init", lambda container: None)
        monkeypatch.setattr(runner, "_sync_isolate_cleanup", lambda container: None)
        monkeypatch.setattr(runner, "_sync_run_isolate", lambda *args: 0)
        monkeypatch.setattr(runner, "_read_isolate_cgroup_peak_pids", lambda container: 1)
        monkeypatch.setattr(
            runner,
            "_get_file_text_safe",
            lambda container, path, size: "time:0.01\ntime-wall:0.02\ncg-mem:900\nexitcode:0\n",
        )
        monkeypatch.setattr(runner, "_get_file_size_safe", lambda container, path: 3)

        def strict(container: Any, path: str, limit: int) -> bytes:
            if isinstance(stdout, Exception):
                raise stdout
            return stdout

        monkeypatch.setattr(runner, "_get_file_bytes_strict", strict)
        monkeypatch.setattr(
            runner,
            "_get_file_bytes_safe",
            lambda container, path, limit: b"debug line\n" if path == STDERR_PATH else b"",
        )

    async def run(self, expected_output: bytes | None) -> RunResult:
        docker_client = Mock()
        with ThreadPoolExecutor(max_workers=2) as executor:
            return await runner.run_test_case(
                container_id="c",
                language=default_language_registry()["python3"],
                limits=ProblemLimits(
                    time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=4096
                ),
                artifact_data=b"a",
                input_data=b"i",
                expected_output=expected_output,
                docker_client=docker_client,
                executor=executor,
            )


async def test_a_clean_deferred_run_is_never_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    box = _Box(monkeypatch, b"7 3\n")

    result = await box.run(expected_output=None)

    assert (result.verdict, result.captured_stdout, result.output_bytes) == (Verdict.AC, b"7 3\n", 4)
    # The contestant's stderr is kept for its normal case result.
    assert result.stderr_excerpt == b"debug line\n"
    box.compared.assert_not_called()


async def test_an_unreadable_output_is_retried_never_staged_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from autojudge.container_io import _get_file_bytes_strict

    container = Mock()
    container.get_archive.side_effect = OSError("container gone")
    with pytest.raises(RecoverableIsolateError) as raised:
        _get_file_bytes_strict(container, "/sandbox/stdout", 100)

    assert is_recoverable_isolate_runtime_error(raised.value)
    box = _Box(monkeypatch, raised.value)
    with pytest.raises(RecoverableIsolateError):
        await box.run(expected_output=None)


async def test_an_unreadable_output_retries_the_case_on_a_fresh_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """The strict read's error goes through the case loop's own retry, never to the checker (#381)."""
    from functools import partial

    from autojudge.standard_case_attempts import CaseContainer, run_standard_case

    calls: list[str] = []

    async def run(**kwargs: Any) -> RunResult:
        calls.append(kwargs["container_id"])
        if len(calls) == 1:
            raise RecoverableIsolateError("Could not read /sandbox/stdout back from the run container")
        return RunResult(verdict=Verdict.AC, wall_time_ms=1, output_bytes=2, captured_stdout=b"42")

    monkeypatch.setattr("autojudge.repetitions.run_test_case", run)
    pool = AsyncMock()
    pool.acquire = AsyncMock(return_value="fresh")
    container = CaseContainer(pool, "python3", container_id="first")

    outcome = await run_standard_case(
        ordinal=1,
        container=container,
        run_repetitions=partial(
            _run_repeated_test_case,
            language=Mock(),
            limits=ProblemLimits(time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=4096),
            artifact_data=b"a",
            input_data=b"i",
            expected_output=None,
            docker_client=Mock(),
            executor=Mock(),
        ),
        dispatch_id=None,
        record_attempt=None,
        on_progress=None,
        log_label="test",
        log_context={},
    )

    assert calls == ["first", "fresh"]
    assert outcome.result.captured_stdout == b"42"
    pool.release.assert_awaited_once_with("first")
