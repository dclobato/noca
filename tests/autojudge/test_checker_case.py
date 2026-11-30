#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The per-case checker rule: one retry, failure ownership, container lifecycle (#381)."""

from __future__ import annotations

import signal
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from autojudge import checker_case
from autojudge.checker_case import CheckerAttemptRecord, CheckerFailure, OutputCheckerJudge, PreparedOutputChecker
from autojudge.checker_runner import CheckerAttemptResult
from autojudge.checker_verdict import (
    COMMUNICATION_FAILURE,
    OPERATIONAL_FAILURE,
    STAGING_FAILURE,
    WATCHDOG_FAILURE,
    CheckerClassification,
    CheckerOutcomeKind,
)
from autojudge.operational import JudgeConfigurationError, OperationalFailureReason
from autojudge.pool import PoolExhaustedError
from autojudge.testcase_snapshot import SnapshotCase
from autojudge.types import CompileResult
from shared.enumerations import OutputCheckerFailureReason, Verdict
from shared.language_registry import default_language_registry


def _verdict(verdict: Verdict) -> CheckerAttemptResult:
    return CheckerAttemptResult(
        CheckerClassification(CheckerOutcomeKind.VERDICT, verdict=verdict), exit_code=0, stdout_bytes=0
    )


AC, WA, PE = _verdict(Verdict.AC), _verdict(Verdict.WA), _verdict(Verdict.PE)
CRASH = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CRASH, failure_reason=OutputCheckerFailureReason.SIGNAL),
    exit_signal=signal.SIGSEGV,
)
WATCHDOG = CheckerAttemptResult(WATCHDOG_FAILURE)
LOCAL = CheckerAttemptResult(COMMUNICATION_FAILURE)
KILLED = CheckerAttemptResult(OPERATIONAL_FAILURE, exit_signal=signal.SIGKILL)
STAGING = CheckerAttemptResult(STAGING_FAILURE, error=OSError("disk full"))
CONTRACT = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CONTRACT, failure_reason=OutputCheckerFailureReason.CONTRACT_EXIT),
    exit_code=3,
)
UNDOCUMENTED = CheckerAttemptResult(
    CheckerClassification(CheckerOutcomeKind.CONTRACT, failure_reason=OutputCheckerFailureReason.UNDOCUMENTED_EXIT),
    exit_code=7,
)


class _Rig:
    """A judge whose attempts replay ``attempts`` and whose pool hands out numbered containers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, attempts: list[CheckerAttemptResult]) -> None:
        self.records: list[CheckerAttemptRecord] = []
        self.containers_used: list[str] = []
        self.progress = AsyncMock()
        self.pool = AsyncMock()
        self._acquired = 0

        async def acquire(language_id: str) -> str:
            self._acquired += 1
            return f"checker-{self._acquired}"

        self.pool.acquire.side_effect = acquire
        remaining = list(attempts)

        async def attempt(**kwargs: Any) -> CheckerAttemptResult:
            self.containers_used.append(kwargs["container_id"])
            return remaining.pop(0)

        async def record(record: CheckerAttemptRecord) -> None:
            self.records.append(record)

        monkeypatch.setattr(checker_case, "run_checker_attempt", attempt)
        monkeypatch.setattr(checker_case, "_put_bytes", lambda container, data, path: None)
        self.executor = ThreadPoolExecutor(max_workers=2)
        self.judge = OutputCheckerJudge(
            checker=PreparedOutputChecker(
                default_language_registry()["python3"], CompileResult(True, 0, "", b"chk"), "print(1)"
            ),
            environment={},
            pool_manager=self.pool,
            record_attempt=record,
            on_progress=self.progress,
            docker_client=Mock(),
            executor=self.executor,
            watchdog_seconds=5,
        )

    async def check(self, ordinal: int = 1) -> checker_case.CheckedCase:
        case = SnapshotCase(test_case_id=f"tc-{ordinal}", ordinal=ordinal, input_data=b"in", reference_output=b"ref")
        return await self.judge.check(case, b"out")

    @property
    def released(self) -> list[str]:
        return [call.args[0] for call in self.pool.release.await_args_list]


@pytest.mark.parametrize(
    "first", [CRASH, WATCHDOG, LOCAL, KILLED, STAGING], ids=lambda r: str(r.classification.failure_reason)
)
async def test_any_failed_first_attempt_is_retried_and_a_clean_retry_decides(
    monkeypatch: pytest.MonkeyPatch, first: CheckerAttemptResult
) -> None:
    rig = _Rig(monkeypatch, [first, AC])

    checked = await rig.check()

    assert (checked.verdict, checked.failure) == (Verdict.AC, None)
    assert [record.attempt_number for record in rig.records] == [1, 2]
    # The retry ran in a fresh container; the failed one was destroyed first.
    assert rig.containers_used == ["checker-1", "checker-2"]
    assert rig.released == ["checker-1"]
    assert rig.progress.await_count == 2


@pytest.mark.parametrize(("result", "verdict"), [(WA, Verdict.WA), (PE, Verdict.PE)])
async def test_a_clean_rejection_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, result: CheckerAttemptResult, verdict: Verdict
) -> None:
    rig = _Rig(monkeypatch, [result])

    checked = await rig.check()

    assert checked.verdict is verdict
    assert len(rig.records) == 1
    assert rig.released == ["checker-1"]


@pytest.mark.parametrize("result", [CONTRACT, UNDOCUMENTED], ids=["exit-3", "exit-7"])
async def test_a_contract_exit_fails_without_a_retry(
    monkeypatch: pytest.MonkeyPatch, result: CheckerAttemptResult
) -> None:
    rig = _Rig(monkeypatch, [result])

    checked = await rig.check()

    assert (checked.verdict, checked.failure, checked.operational_error) == (None, CheckerFailure.CONTRACT, None)
    assert len(rig.records) == 1
    assert str(result.exit_code) in checked.failure_message


async def test_two_checker_crashes_are_the_checkers_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, [CRASH, WATCHDOG])

    checked = await rig.check()

    assert (checked.verdict, checked.failure, checked.operational_error) == (None, CheckerFailure.CRASH, None)


@pytest.mark.parametrize(
    ("attempts", "reason"),
    [
        ([LOCAL, CRASH], OperationalFailureReason.INTERACTION),
        ([CRASH, LOCAL], OperationalFailureReason.INTERACTION),
        ([KILLED, CRASH], OperationalFailureReason.VALIDATOR_KILLED),
        ([CRASH, KILLED], OperationalFailureReason.VALIDATOR_KILLED),
        ([LOCAL, LOCAL], OperationalFailureReason.INTERACTION),
    ],
    ids=["local-crash", "crash-local", "killed-crash", "crash-killed", "local-local"],
)
async def test_one_worker_fault_keeps_the_case_operational(
    monkeypatch: pytest.MonkeyPatch, attempts: list[CheckerAttemptResult], reason: OperationalFailureReason
) -> None:
    rig = _Rig(monkeypatch, attempts)

    checked = await rig.check()

    assert checked.failure is CheckerFailure.OPERATIONAL
    assert checked.operational_error is not None and checked.operational_error.reason is reason


@pytest.mark.parametrize("attempts", [[STAGING, STAGING], [STAGING, CRASH], [CRASH, STAGING]])
async def test_a_staging_failure_is_never_the_checkers_fault(
    monkeypatch: pytest.MonkeyPatch, attempts: list[CheckerAttemptResult]
) -> None:
    rig = _Rig(monkeypatch, attempts)

    checked = await rig.check()

    assert checked.failure is CheckerFailure.STAGING
    assert checked.operational_error is not None
    assert checked.operational_error.reason is OperationalFailureReason.CHECKER_STAGING


async def test_a_container_that_cannot_be_acquired_is_operational(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, [])
    rig.pool.acquire.side_effect = PoolExhaustedError("no checker container")

    checked = await rig.check()

    assert checked.failure is CheckerFailure.OPERATIONAL
    assert checked.operational_error is not None
    assert checked.operational_error.reason is OperationalFailureReason.POOL_EXHAUSTED
    assert [record.result.classification.failure_reason for record in rig.records] == [
        OutputCheckerFailureReason.OPERATIONAL
    ] * 2


async def test_a_missing_image_is_a_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import docker.errors

    rig = _Rig(monkeypatch, [])
    rig.pool.acquire.side_effect = docker.errors.ImageNotFound("no image")

    checked = await rig.check()

    assert isinstance(checked.operational_error, JudgeConfigurationError)


async def test_the_container_is_reused_only_after_a_clean_ac(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, [AC, AC, CRASH, AC, AC])

    for ordinal in (1, 2, 3, 4):
        await rig.check(ordinal)
    await rig.judge.close()

    # Cases 1-2 share checker-1; case 3's crash discards it; its retry and case 4 share checker-2.
    assert rig.containers_used == ["checker-1", "checker-1", "checker-1", "checker-2", "checker-2"]
    assert rig.released == ["checker-1", "checker-2"]
    assert [(record.test_case_ordinal, record.attempt_number) for record in rig.records] == [
        (1, 1),
        (2, 1),
        (3, 1),
        (3, 2),
        (4, 1),
    ]


async def test_close_destroys_the_container_and_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, [AC])

    await rig.check()
    await rig.judge.close()
    await rig.judge.close()

    assert rig.released == ["checker-1"]
