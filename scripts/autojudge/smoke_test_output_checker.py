#!/usr/bin/env python3
#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Exercise both output-checker sample problems using real judge images.

Run with ``uv run scripts/autojudge/smoke_test_output_checker.py``. The smoke
test opens no database or queue connection.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import docker

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autojudge.checker_case import CheckerAttemptRecord, OutputCheckerJudge, PreparedOutputChecker
from autojudge.compiler import compile_submission
from autojudge.config import settings
from autojudge.custom_validator_submission import build_validator_environment
from autojudge.pool import PoolManager
from autojudge.runner import run_test_case
from autojudge.testcase_snapshot import SnapshotCase
from autojudge.types import SubmissionSource
from scripts.autojudge.smoke_test_judge import PROBLEM_LIMITS, REPO_ROOT, _apply_image_registry
from shared.enumerations import Verdict
from shared.language_registry import LanguageConfig, default_language_registry, get_language

PROBLEMS = ("path", "tolerance")
LANGUAGES = ("python3", "gcc-cpp23", "gcc-c17", "java")
# Each probe uses the input of the indicated committed sample.
WRONG_OUTPUTS: dict[str, dict[int, tuple[tuple[str, bytes], ...]]] = {
    "path": {1: (("repeated vertex", b"1 2 1 3 5\n"), ("missing edge", b"1 5\n"))},
    "tolerance": {
        1: (("outside absolute tolerance", b"0.005002\n"),),
        2: (("outside relative tolerance", b"500.001\n"),),
    },
}


@dataclass(frozen=True)
class SampleCase:
    """The snapshot staged for the checker and the saved contestant answer."""

    snapshot: SnapshotCase
    sample_output: bytes


def load_cases(directory: Path) -> dict[int, SampleCase]:
    """Read each input, its public output, and its optional private reference."""
    cases: dict[int, SampleCase] = {}
    for path in sorted((directory / "in").glob("*.in")):
        ordinal = int(path.stem)
        if ordinal in cases:
            raise ValueError(f"{directory.name}: duplicate ordinal {ordinal}")
        reference = directory / "reference" / f"{path.stem}.ref"
        cases[ordinal] = SampleCase(
            snapshot=SnapshotCase(
                test_case_id=path.stem,
                ordinal=ordinal,
                input_data=path.read_bytes(),
                reference_output=reference.read_bytes() if reference.exists() else None,
            ),
            sample_output=(directory / "out" / f"{path.stem}.out").read_bytes(),
        )
    if not cases:
        raise ValueError(f"No sample inputs found in {directory / 'in'}")
    return cases


async def ignore_attempt(_attempt: CheckerAttemptRecord) -> None:
    """Discard the persistence event from this local smoke test."""


async def expect_verdict(
    judge: OutputCheckerJudge,
    case: SnapshotCase,
    output: bytes,
    expected: Verdict,
    label: str,
) -> None:
    """Run the real checker and report a mismatch with its diagnostic excerpts."""
    checked = await judge.check(case, output)
    if checked.verdict != expected:
        actual = checked.verdict.value if checked.verdict is not None else checked.failure_message
        message = f"case {case.ordinal:03d}, {label}: expected {expected.value}, got {actual}"
        if checked.operational_error is not None:
            message += f" {checked.operational_error}"
        if checked.last_attempt is not None:
            attempt = checked.last_attempt
            message += f" (checker stdout: {attempt.stdout_excerpt[:500]!r}, stderr: {attempt.stderr_excerpt[:500]!r})"
        raise RuntimeError(message)
    print(f"  {case.ordinal:03d} {label}: {expected.value}")


async def run_problem(
    problem: str,
    language: LanguageConfig,
    pool: PoolManager,
    client: docker.DockerClient,
    executor: ThreadPoolExecutor,
) -> None:
    """Compile both programs and judge the submitted, public, and rejected outputs."""
    directory = REPO_ROOT / "sample_question" / f"output_checker_{problem}"
    cases = load_cases(directory)
    compiled = {}
    for basename in ("main", "sample-validator"):
        source_path = directory / f"{basename}{language.default_extension}"
        source = SubmissionSource(
            judgment_id=f"checker-smoke-{problem}-{language.id}",
            submission_id=f"checker-smoke-{basename}",
            source_code=source_path.read_text(encoding="utf-8"),
        )
        result = await compile_submission(source, language, client, executor)
        if not result.success or result.artifact_data is None:
            raise RuntimeError(f"Compilation failed for {source_path.name}\n{result.compile_log}")
        compiled[basename] = (source, result)
    _, solution = compiled["main"]
    checker_source, checker = compiled["sample-validator"]

    async with AsyncExitStack() as stack:
        container = await pool.acquire(language.id)
        stack.push_async_callback(pool.release, container)
        judge = OutputCheckerJudge(
            checker=PreparedOutputChecker(language, checker, checker_source.source_code),
            environment=build_validator_environment(limits=PROBLEM_LIMITS, user_language_id=language.id),
            pool_manager=pool,
            record_attempt=ignore_attempt,
            on_progress=None,
            docker_client=client,
            executor=executor,
            watchdog_seconds=settings.CUSTOM_VALIDATOR_WATCHDOG_SECONDS,
        )
        stack.push_async_callback(judge.close)

        for case in cases.values():
            snapshot = case.snapshot
            run = await run_test_case(
                container_id=container,
                language=language,
                limits=PROBLEM_LIMITS,
                artifact_data=solution.artifact_data or b"",
                input_data=snapshot.input_data,
                expected_output=None,
                docker_client=client,
                executor=executor,
            )
            if run.verdict is not Verdict.AC or run.captured_stdout is None:
                raise RuntimeError(
                    f"case {snapshot.ordinal:03d}: contestant execution returned {run.verdict.value}"
                    f" (exit {run.exit_code}, captured stdout: {run.captured_stdout is not None},"
                    f" stderr: {run.stderr_excerpt[:500]!r})"
                )
            await expect_verdict(judge, snapshot, run.captured_stdout, Verdict.AC, "solution output")
            await expect_verdict(judge, snapshot, case.sample_output, Verdict.AC, "saved sample output")

        for ordinal, probes in WRONG_OUTPUTS[problem].items():
            for label, output in probes:
                await expect_verdict(judge, cases[ordinal].snapshot, output, Verdict.WA, label)


async def main(problems: tuple[str, ...], language_ids: tuple[str, ...]) -> int:
    """Run the selected combinations and return a nonzero status if any fails."""
    registry = default_language_registry()
    languages = {name: _apply_image_registry(get_language(registry, name)) for name in language_ids}
    passed = 0
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="checker-smoke") as executor:
        client = docker.DockerClient(base_url=settings.DOCKER_BASE_URL, timeout=60)
        try:
            pool = PoolManager(languages)
            try:
                for problem in problems:
                    for language in languages.values():
                        label = f"{problem} / {language.id}"
                        print(f"\n{label}")
                        try:
                            await run_problem(problem, language, pool, client, executor)
                        except Exception as error:
                            print(f"FAIL {label}: {error}", file=sys.stderr)
                        else:
                            passed += 1
                            print(f"PASS {label}")
            finally:
                await pool.shutdown()
        finally:
            client.close()

    total = len(problems) * len(languages)
    print(f"\n{passed}/{total} problem/language combinations passed.")
    return 0 if passed == total else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Smoke test the NOCA output-checker sample problems")
    parser.add_argument("--problem", choices=(*PROBLEMS, "all"), default="all", help="Sample to run (default: all)")
    parser.add_argument(
        "--language", "-l", choices=(*LANGUAGES, "all"), default="all", help="Language for both programs (default: all)"
    )
    args = parser.parse_args()
    problems = PROBLEMS if args.problem == "all" else (args.problem,)
    language_ids = LANGUAGES if args.language == "all" else (args.language,)
    raise SystemExit(asyncio.run(main(problems, language_ids)))
