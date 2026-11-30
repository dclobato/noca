#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""One output-checker attempt: staging, the run, stream capture, classification (#381)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import Mock

import pytest

from autojudge import checker_runner
from autojudge.box_registry import registry as box_registry
from autojudge.checker_runner import CHECKER_STDERR_CAP_BYTES, CHECKER_STDOUT_CAP_BYTES, run_checker_attempt
from autojudge.checker_verdict import CheckerOutcomeKind
from autojudge.sandbox import build_validator_isolate_command
from autojudge.testcase_snapshot import SnapshotCase
from shared.enumerations import OutputCheckerFailureReason, Verdict
from shared.language_registry import default_language_registry

_META_WA = "time:0.010\ntime-wall:0.020\ncg-mem:1500\nexitcode:1\n"


class _FakeEndpoint:
    """An attached exec that replays fixed output chunks."""

    def __init__(
        self,
        stdout: list[bytes],
        stderr: list[bytes] | None = None,
        *,
        hang: bool = False,
        reader_error: BaseException | None = None,
    ) -> None:
        self._stdout = [*stdout, b""]
        self._stderr = [*(stderr or []), b""]
        self._hang = hang
        self.reader_error = reader_error
        self.terminated = False
        self.stdin_closed = False

    @staticmethod
    def _next(chunks: list[bytes], size: int) -> bytes:
        """Return at most ``size`` bytes, keeping the rest of the frame like the real endpoint."""
        if not chunks:
            return b""
        chunk = chunks.pop(0)
        if len(chunk) > size:
            chunks.insert(0, chunk[size:])
        return chunk[:size]

    async def read_stdout(self, size: int) -> bytes:
        if self._hang and len(self._stdout) == 1:
            await asyncio.sleep(3600)
        return self._next(self._stdout, size)

    async def read_stderr(self, size: int) -> bytes:
        return self._next(self._stderr, size)

    async def close_stdin(self) -> None:
        self.stdin_closed = True

    async def wait(self) -> tuple[int | None, None]:
        return 1, None

    async def terminate(self) -> None:
        self.terminated = True


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, endpoint: _FakeEndpoint, meta: str | None = _META_WA) -> None:
        self.calls: list[str] = []
        self.commands: list[list[str]] = []
        self.container = Mock()
        self.container.put_archive.side_effect = lambda path, data: self.calls.append(f"put:{path}") or True
        self.container.exec_run.side_effect = lambda cmd, user: (
            self.calls.append("data:" + cmd[-1]) or Mock(exit_code=0, output=b"")
        )
        self.endpoint = endpoint
        monkeypatch.setattr(checker_runner, "_sync_isolate_cleanup", lambda container: self.calls.append("cleanup"))
        monkeypatch.setattr(checker_runner, "_sync_reset_run_artifacts", lambda container: self.calls.append("reset"))
        monkeypatch.setattr(checker_runner, "_sync_isolate_init", lambda container: self.calls.append("init"))

        def build(container: Any, language: Any, environment: Any, extra_dirs: tuple[str, ...] = ()) -> list[str]:
            command = ["isolate", *(f"--dir={path}" for path in extra_dirs)]
            self.commands.append(command)
            return command

        async def start(**kwargs: Any) -> _FakeEndpoint:
            self.calls.append("start")
            return endpoint

        monkeypatch.setattr(checker_runner, "build_validator_isolate_command", build)
        monkeypatch.setattr(checker_runner.DockerExecEndpoint, "start", start)
        monkeypatch.setattr(checker_runner, "_get_file_text_safe", lambda container, path, size: meta)

    async def run(self, watchdog_seconds: float = 5.0) -> checker_runner.CheckerAttemptResult:
        docker_client = Mock()
        docker_client.containers.get.return_value = self.container
        with ThreadPoolExecutor(max_workers=2) as executor:
            return await run_checker_attempt(
                container_id="checker-1",
                language=default_language_registry()["python3"],
                case=SnapshotCase(test_case_id="tc", ordinal=1, input_data=b"in", reference_output=None),
                contestant_output=b"out",
                environment={"USER_LANGUAGE": "python3"},
                docker_client=docker_client,
                executor=executor,
                watchdog_seconds=watchdog_seconds,
            )


async def test_staging_resets_the_previous_run_before_anything_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([b"Wrong Answer\n"], [b"too many rounds"]))

    result = await harness.run()

    # The old meta file is deleted before the run, so it can never decide a verdict.
    assert harness.calls == ["cleanup", "reset", "data:rm -rf /data && mkdir -m 0777 /data", "put:/", "init", "start"]
    assert harness.commands == [["isolate", "--dir=/data"]]
    assert harness.endpoint.stdin_closed
    assert result.classification.verdict is Verdict.WA
    assert (result.exit_code, result.wall_time_ms, result.memory_kb) == (1, 20, 1500)
    assert (result.stdout_excerpt, result.stderr_excerpt, result.stdout_bytes) == (
        b"Wrong Answer\n",
        b"too many rounds",
        13,
    )
    assert not result.stdout_truncated


async def test_a_failed_copy_is_a_staging_failure_and_nothing_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([]))
    harness.container.put_archive.side_effect = None
    harness.container.put_archive.return_value = False

    result = await harness.run()

    assert result.classification.kind is CheckerOutcomeKind.STAGING
    assert result.classification.failure_reason is OutputCheckerFailureReason.STAGING
    assert "start" not in harness.calls
    assert (result.exit_code, result.wall_time_ms, result.stdout_bytes) == (None, None, None)


@pytest.mark.parametrize(
    ("chunks", "kept", "truncated"),
    [
        ([b"a" * CHECKER_STDOUT_CAP_BYTES], CHECKER_STDOUT_CAP_BYTES, False),
        ([b"a" * CHECKER_STDOUT_CAP_BYTES, b"b"], CHECKER_STDOUT_CAP_BYTES, True),
        ([b"a" * 100_000] * 5, CHECKER_STDOUT_CAP_BYTES, True),
    ],
    ids=["exactly-the-cap", "one-byte-over", "drained-far-past-the-cap"],
)
async def test_stdout_keeps_256_kib_and_flags_the_rest(
    monkeypatch: pytest.MonkeyPatch, chunks: list[bytes], kept: int, truncated: bool
) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint(chunks, [b"e" * (CHECKER_STDERR_CAP_BYTES + 10)]))

    result = await harness.run()

    assert len(result.stdout_excerpt) == kept
    assert result.stdout_truncated is truncated
    assert result.stdout_bytes == sum(len(chunk) for chunk in chunks)
    # stderr keeps 16 KiB with no flag at all.
    assert len(result.stderr_excerpt) == CHECKER_STDERR_CAP_BYTES


async def test_the_watchdog_is_a_checker_crash_that_kills_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([b"partial"], hang=True))

    result = await harness.run(watchdog_seconds=0.05)

    assert result.classification.kind is CheckerOutcomeKind.CRASH
    assert result.classification.failure_reason is OutputCheckerFailureReason.WATCHDOG
    assert harness.endpoint.terminated
    assert result.stdout_excerpt == b"partial"


async def test_a_broken_stream_is_the_workers_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([b"AC"], reader_error=ConnectionResetError("gone")))

    result = await harness.run()

    assert result.classification.verdict is None
    assert result.classification.failure_reason is OutputCheckerFailureReason.COMMUNICATION


async def test_missing_metadata_is_the_workers_fault_never_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([b"Accepted"]), meta=None)

    result = await harness.run()

    assert result.classification.verdict is None
    assert result.classification.failure_reason is OutputCheckerFailureReason.COMMUNICATION


async def test_an_exec_that_cannot_start_is_operational(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch, _FakeEndpoint([]))

    async def broken(**kwargs: Any) -> None:
        raise RuntimeError("docker exec failed")

    monkeypatch.setattr(checker_runner.DockerExecEndpoint, "start", broken)

    result = await harness.run()

    assert result.classification.failure_reason is OutputCheckerFailureReason.OPERATIONAL
    assert isinstance(result.error, RuntimeError)


def test_the_checker_box_binds_data_read_write_before_its_options_end() -> None:
    container = Mock(id="checker-box-container")
    box_registry.allocate(container.id)
    try:
        command = build_validator_isolate_command(
            container, default_language_registry()["python3"], {"A": "1"}, extra_dirs=("/data",)
        )
    finally:
        box_registry.release(container.id)

    assert "--dir=/data=/data:rw" in command
    assert command.index("--dir=/data=/data:rw") < command.index("--")
