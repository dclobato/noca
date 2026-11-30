#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Standard judging, profiling repetitions, and failures on both Python runtimes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import docker
import pytest

from autojudge.compiler import compile_submission
from autojudge.pool import PoolManager
from autojudge.runner import run_test_case
from autojudge.types import ProblemLimits, SubmissionSource
from shared.enumerations import Verdict
from shared.language_registry import LanguageConfig

pytestmark = pytest.mark.real_docker


@pytest.mark.parametrize(
    ("source", "expected", "time_ms", "memory_kb", "repetitions", "verdict"),
    [
        ("import sys; print(sum(map(int, sys.stdin.read().split())))", b"5\n", 2000, 262144, 1, Verdict.AC),
        ("import sys; print(sys.implementation.name)", b"{implementation}\n", 2000, 262144, 1, Verdict.AC),
        ("print(0)", b"5\n", 2000, 262144, 1, Verdict.WA),
        ("raise RuntimeError('broken')", b"", 2000, 262144, 1, Verdict.RE),
        ("while True: pass", b"", 300, 262144, 1, Verdict.TLE),
        ("data = bytearray(512 * 1024 * 1024); print(len(data))", b"", 2000, 65536, 1, Verdict.MLE),
        ("print(5)", b"5\n", 2000, 262144, 3, Verdict.AC),
    ],
    ids=[
        "accepted",
        "interpreter-identity",
        "wrong-answer",
        "runtime-error",
        "time-limit",
        "memory-limit",
        "profiling",
    ],
)
async def test_python_runtime_judgments(
    python_runtime: LanguageConfig,
    runtime_docker_client: docker.DockerClient,
    runtime_pool: PoolManager,
    source: str,
    expected: bytes,
    time_ms: int,
    memory_kb: int,
    repetitions: int,
    verdict: Verdict,
) -> None:
    """Use real syntax checking, source transfer, isolate, and verdict classification."""
    expected = expected.replace(b"{implementation}", b"pypy" if python_runtime.id == "pypy3" else b"cpython")
    with ThreadPoolExecutor(max_workers=4) as executor:
        compiled = await compile_submission(
            SubmissionSource("runtime-test", "runtime-test", source), python_runtime, runtime_docker_client, executor
        )
        assert compiled.success, compiled.compile_log
        assert compiled.artifact_data == source.encode()
        container = await runtime_pool.acquire(python_runtime.id)
        try:
            result = await run_test_case(
                container_id=container,
                language=python_runtime,
                limits=ProblemLimits(time_ms, memory_kb, 64, 65536, repetitions=repetitions),
                artifact_data=compiled.artifact_data,
                input_data=b"2 3\n",
                expected_output=expected,
                docker_client=runtime_docker_client,
                executor=executor,
            )
        finally:
            await runtime_pool.release(container, python_runtime.id)
        assert result.verdict == verdict, result


async def test_python_runtime_syntax_errors(
    python_runtime: LanguageConfig, runtime_docker_client: docker.DockerClient
) -> None:
    """Reject syntax errors in the compile phase before creating a run container."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        compiled = await compile_submission(
            SubmissionSource("syntax-test", "syntax-test", "def invalid(:"),
            python_runtime,
            runtime_docker_client,
            executor,
        )
    assert not compiled.success
    assert compiled.artifact_data is None
    assert "SyntaxError" in compiled.compile_log


async def test_token_validator_sample_on_python_runtimes(
    python_runtime: LanguageConfig,
    runtime_docker_client: docker.DockerClient,
    runtime_pool: PoolManager,
) -> None:
    """Judge the shipped main.py against all ten sample input/output pairs."""
    sample = Path(__file__).parents[2] / "sample_question" / "token_validator"
    with ThreadPoolExecutor(max_workers=4) as executor:
        compiled = await compile_submission(
            SubmissionSource("sample", "sample", (sample / "main.py").read_text()),
            python_runtime,
            runtime_docker_client,
            executor,
        )
        assert compiled.success, compiled.compile_log
        assert compiled.artifact_data is not None
        container = await runtime_pool.acquire(python_runtime.id)
        try:
            inputs = sorted(path for path in (sample / "in").iterdir() if path.is_file())
            assert len(inputs) == 10
            for input_path in inputs:
                result = await run_test_case(
                    container_id=container,
                    language=python_runtime,
                    limits=ProblemLimits(2000, 262144, 64, 65536),
                    artifact_data=compiled.artifact_data,
                    input_data=input_path.read_bytes(),
                    expected_output=(sample / "out" / input_path.name).read_bytes(),
                    docker_client=runtime_docker_client,
                    executor=executor,
                )
                assert result.verdict == Verdict.AC, (input_path.name, result)
        finally:
            await runtime_pool.release(container, python_runtime.id)
