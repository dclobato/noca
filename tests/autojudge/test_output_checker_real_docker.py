#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Output-checker judging against real Docker containers and isolate (#381).

The Contest and Arena jobs run end to end -- real compilation, real contestant
runs, a real checker in its own container -- with only the database faked, so
the persisted attempts and the containment decision can be inspected.

Run with ``NOCA_RUN_REAL_DOCKER_TESTS=1`` once the python3 judge images exist.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import docker
import pytest
import pytest_asyncio
from _snapshot_helpers import make_snapshot, snapshot_db

from autojudge import arena_submission_job, checker_runner, checker_staging, submission_job
from autojudge.checker_runner import CHECKER_STDOUT_CAP_BYTES
from autojudge.config import settings
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.pool import PoolManager
from autojudge.types import (
    ActiveOutputChecker,
    CustomValidatorDispatchState,
    ProblemLimits,
    QueuedArenaSubmission,
    QueuedSubmission,
)
from shared.enumerations import ProblemValidatorType, Verdict
from shared.language_registry import LanguageConfig

pytestmark = [pytest.mark.real_docker, pytest.mark.asyncio]

# The first input token chooses what the checker does, so one checker serves every test.
CHECKER = """\
import os
import sys
import time

case = open("/data/testcase.in").read().split()
out = open("/data/contestant.out").read()
mode = case[0]
if mode == "sum":
    expected = str(int(case[1]) + int(case[2]))
    if out.split() == [expected]:
        print("Accepted")
        sys.exit(0)
    print("Wrong Answer")
    print(f"expected {expected}, got {out!r}", file=sys.stderr)
    sys.exit(1)
if mode == "pe":
    sys.exit(2)
if mode == "contract":
    print("missing reference.out", file=sys.stderr)
    sys.exit(3)
if mode == "crash":
    os.abort()
if mode == "sleep":
    time.sleep(600)
if mode == "flag":
    if os.path.exists("/data/crash.flag"):
        os.abort()
    sys.exit(0)
if mode == "flood":
    sys.stdout.write("y" * (400 * 1024))
    sys.exit(1)
if mode == "env":
    want = {
        "USER_LANGUAGE": "python3",
        "PROBLEM_REPETITIONS": "3",
    }
    wrong = {key: os.environ.get(key) for key, value in want.items() if os.environ.get(key) != value}
    if wrong or any(name.startswith("PROBLEM_OUTPUT_") and name != "PROBLEM_OUTPUT_LIMIT" for name in os.environ):
        print(f"bad environment: {wrong}", file=sys.stderr)
        sys.exit(3)
    sys.exit(0)
if mode.startswith("ref-"):
    present = os.path.exists("/data/reference.out")
    size = os.path.getsize("/data/reference.out") if present else None
    ok = {"ref-absent": not present, "ref-empty": size == 0, "ref-present": bool(size)}[mode]
    sys.exit(0 if ok else 1)
if mode == "lastrun":
    # The contestant numbers every run it makes in this container; only the last
    # repetition of a case has a number divisible by the repetition count.
    runs = int(out.split()[1])
    sys.exit(0 if runs % int(os.environ["PROBLEM_REPETITIONS"]) == 0 else 1)
if mode == "fresh":
    # Nothing a previous case or attempt wrote may survive.
    stale = os.path.exists("/tmp/mark") or os.path.exists("/data/mark")
    open("/tmp/mark", "w").write("x")
    open("/data/mark", "w").write("x")
    sys.exit(1 if stale else 0)
sys.exit(3)
"""

# Counts its own runs in /sandbox (which survives the repetitions of every case in
# the container), prints the sum for a "sum" case with untidy whitespace the checker
# must accept, its run number for "lastrun", and otherwise a placeholder plus a
# stderr line that must survive in its normal case result.
CONTESTANT = """\
import sys

try:
    runs = int(open("/sandbox/runs").read())
except (OSError, ValueError):
    runs = 0
runs += 1
open("/sandbox/runs", "w").write(str(runs))
case = input().split()
if case[0] == "sum":
    print("  ", int(case[1]) + int(case[2]), "  ")
elif case[0] == "lastrun":
    print("run", runs)
else:
    print("x")
    print("dbg", file=sys.stderr)
"""

_LIMITS = ProblemLimits(
    time_limit_ms=2000, memory_limit_kb=262144, pids_limit=64, output_limit_in_bytes=65536, repetitions=3
)


@pytest_asyncio.fixture
async def counting_pool(python3: LanguageConfig) -> AsyncGenerator[tuple[PoolManager, list[str]]]:
    """A live pool that records every container it hands out."""
    manager = PoolManager({python3.id: python3}, language_ids=[python3.id])
    acquired: list[str] = []
    original = manager.acquire

    async def acquire(language_id: str) -> str:
        container_id = await original(language_id)
        acquired.append(container_id)
        return container_id

    manager.acquire = acquire  # type: ignore[method-assign]
    try:
        yield manager, acquired
    finally:
        await manager.shutdown()


def _db(cases: list[tuple[str, bytes | None]]) -> AsyncMock:
    snapshot = make_snapshot(
        *((f"tc-{ordinal}", ordinal, data.encode(), reference) for ordinal, (data, reference) in enumerate(cases, 1)),
        validator_type=ProblemValidatorType.OUTPUT_CHECKER,
    )
    db = snapshot_db(snapshot)
    db.get_problem_limits = AsyncMock(return_value=_LIMITS)
    db.get_custom_validator_dispatch_state = AsyncMock(
        return_value=CustomValidatorDispatchState(
            ProblemValidatorType.OUTPUT_CHECKER, None, checker=ActiveOutputChecker("python3", CHECKER)
        )
    )
    db.contain_arena_validator_crash = AsyncMock(return_value=[])
    return db


def _valkey() -> AsyncMock:
    valkey = AsyncMock()
    pipeline = Mock()
    pipeline.execute = AsyncMock()
    valkey.pipeline = Mock(return_value=pipeline)
    return valkey


async def _contest(
    cases: list[tuple[str, bytes | None]],
    pool: PoolManager,
    python3: LanguageConfig,
    client: docker.DockerClient,
) -> AsyncMock:
    db = _db(cases)
    with ThreadPoolExecutor(max_workers=4) as executor:
        await submission_job.process_submission_job(
            QueuedSubmission(
                judgment_id="judgment",
                submission_id="submission",
                contest_id="contest",
                contest_start_time=datetime.now(UTC),
                problem_id="problem",
                team_id="team",
                language_id="python3",
                source_code=CONTESTANT,
                autojudge_only=False,
                accept_pe=False,
                stop_updating_scoreboard=0,
            ),
            db,
            _valkey(),
            pool,
            {python3.id: python3},
            client,
            executor,
            "worker",
            "worker:attempt",
        )
    return db


async def _arena(
    cases: list[tuple[str, bytes | None]],
    pool: PoolManager,
    python3: LanguageConfig,
    client: docker.DockerClient,
) -> AsyncMock:
    db = _db(cases)
    with ThreadPoolExecutor(max_workers=4) as executor:
        await arena_submission_job.process_arena_submission_job(
            submission=QueuedArenaSubmission(
                judgment_id="judgment",
                submission_id="submission",
                user_id="user",
                problem_id="problem",
                problem_number=1,
                problem_title="Checked",
                language_id="python3",
                source_code=CONTESTANT,
                limits=_LIMITS,
            ),
            db=db,
            valkey=_valkey(),
            pool_manager=pool,
            language_registry={python3.id: python3},
            docker_client=client,
            executor=executor,
            worker_id="worker",
            attempt_token="worker:attempt",
        )
    return db


def _attempts(db: AsyncMock) -> list[tuple[int, int, Any]]:
    return [
        (call.args[0].test_case_ordinal, call.args[0].attempt_number, call.args[0].result)
        for call in db.record_output_checker_attempt.await_args_list
    ]


def _done_verdict(db: AsyncMock) -> Verdict:
    return db.set_judgment_done.await_args.kwargs["verdict"]


async def test_an_alternative_valid_output_is_accepted_with_one_container(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
) -> None:
    pool, acquired = counting_pool
    cases = [
        ("sum 2 3", b"5\n"),
        ("lastrun", None),
        ("sum 10 20", None),
        ("ref-empty", b""),
        ("ref-absent", None),
        ("env", None),
        ("lastrun", None),
    ]

    db = await _contest(cases, pool, python3, docker_client)

    assert _done_verdict(db) is Verdict.AC
    attempts = _attempts(db)
    # Once per case, after all three repetitions; never a second attempt.
    assert [(ordinal, number) for ordinal, number, _ in attempts] == [(ordinal, 1) for ordinal in range(1, 8)]
    assert attempts[0][2].stdout_excerpt == b"Accepted\n"
    # One contestant container and one checker container serve the whole judgment.
    assert len(acquired) == 2


async def test_wrong_answer_and_presentation_error_are_the_checkers_verdicts(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
) -> None:
    pool, _ = counting_pool

    # The case has no reference, so a checker that needs one rejects it (exit 1).
    wrong = await _contest([("ref-present", None), ("sum 1 1", None)], pool, python3, docker_client)
    assert _done_verdict(wrong) is Verdict.WA
    assert [(ordinal, result.exit_code) for ordinal, _, result in _attempts(wrong)] == [(1, 1)]

    presentation = await _contest([("pe", None), ("sum 1 1", None)], pool, python3, docker_client)
    assert _done_verdict(presentation) is Verdict.PE
    assert len(_attempts(presentation)) == 1  # traversal stopped at the first case


async def test_exit_code_3_fails_the_judgment_without_a_retry(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
) -> None:
    pool, _ = counting_pool

    db = await _contest([("contract", None)], pool, python3, docker_client)

    db.set_judgment_failed.assert_awaited_once()
    assert len(_attempts(db)) == 1
    # The case keeps the contestant's own result, stderr included, without a verdict.
    result = db.insert_test_result.await_args.kwargs
    assert (result["verdict"], result["internal_failure"], result["stderr_excerpt"]) == (None, True, b"dbg\n")
    assert _attempts(db)[0][2].stderr_excerpt == b"missing reference.out\n"


async def test_a_crash_twice_is_held_in_contest_and_contained_in_arena(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
) -> None:
    pool, _ = counting_pool

    with pytest.raises(JudgeOperationalError) as raised:
        await _contest([("crash", None)], pool, python3, docker_client)
    assert raised.value.reason is OperationalFailureReason.VALIDATOR_ABNORMAL_EXIT

    arena = await _arena([("crash", None)], pool, python3, docker_client)
    arena.contain_arena_validator_crash.assert_awaited_once()
    assert [(number, result.exit_signal) for _, number, result in _attempts(arena)] == [(1, 6), (2, 6)]


async def test_a_crash_retried_successfully_continues_judging(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, acquired = counting_pool
    original = checker_staging.build_checker_data_archive
    calls = {"count": 0}

    def flag_first_attempt(case: Any, contestant_output: bytes) -> bytes:
        calls["count"] += 1
        archive = original(case, contestant_output)
        return _with_flag(archive) if calls["count"] == 1 else archive

    monkeypatch.setattr(checker_runner, "build_checker_data_archive", flag_first_attempt)

    db = await _arena([("flag", None), ("fresh", None), ("fresh", None)], pool, python3, docker_client)

    db.set_arena_judgment_done.assert_awaited_once()
    assert db.set_arena_judgment_done.await_args.kwargs["verdict"] is Verdict.AC
    assert [(ordinal, number) for ordinal, number, _ in _attempts(db)] == [(1, 1), (1, 2), (2, 1), (3, 1)]
    db.contain_arena_validator_crash.assert_not_awaited()
    # The crashed container was replaced once; the retry's container served the rest.
    assert len(acquired) == 3


def _with_flag(archive: bytes) -> bytes:
    """Append ``data/crash.flag`` to a staged archive."""
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive)) as source, tarfile.open(fileobj=buffer, mode="w") as target:
        for member in source.getmembers():
            target.addfile(member, source.extractfile(member) if member.isfile() else None)
        flag = tarfile.TarInfo("data/crash.flag")
        flag.size = 0
        target.addfile(flag, io.BytesIO(b""))
    return buffer.getvalue()


async def test_the_watchdog_ends_a_hung_checker(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, _ = counting_pool
    monkeypatch.setattr(settings, "CUSTOM_VALIDATOR_WATCHDOG_SECONDS", 3)

    db = await _arena([("sleep", None)], pool, python3, docker_client)

    db.contain_arena_validator_crash.assert_awaited_once()
    assert [result.classification.failure_reason.value for _, _, result in _attempts(db)] == ["watchdog", "watchdog"]


async def test_a_flood_of_checker_output_is_drained_and_capped(
    counting_pool: tuple[PoolManager, list[str]],
    python3: LanguageConfig,
    docker_client: docker.DockerClient,
) -> None:
    pool, _ = counting_pool

    db = await _contest([("flood", None)], pool, python3, docker_client)

    assert _done_verdict(db) is Verdict.WA
    (attempt,) = [result for _, _, result in _attempts(db)]
    assert len(attempt.stdout_excerpt) == CHECKER_STDOUT_CAP_BYTES
    assert attempt.stdout_truncated
    assert attempt.stdout_bytes == 400 * 1024
