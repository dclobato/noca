#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Both finalization exits of the Arena judge must publish an ArenaVerdictEvent."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import autojudge.arena_submission_job as job_module
from autojudge.arena_submission_job import process_arena_submission_job
from autojudge.interactive_runner import InteractiveAttemptResult
from autojudge.interactive_transcript import InteractiveTranscript, TranscriptLine
from autojudge.interactive_verdict import InteractiveVerdict
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.types import ArenaQueuedTestCase, ProblemLimits, QueuedArenaSubmission, RepetitionCaseResult
from shared.enumerations import CustomValidatorCrashReason, Verdict
from shared.language_registry import default_language_registry
from shared.queue_schema import ArenaVerdictEvent
from shared.services.valkey_service import ARENA_RESULTS_CHANNEL

_REGISTRY = default_language_registry()
_LANGUAGE_ID = next(iter(_REGISTRY))


def _submission() -> QueuedArenaSubmission:
    return QueuedArenaSubmission(
        judgment_id="judgment-1",
        submission_id="submission-1",
        user_id="user-1",
        problem_id="problem-1",
        problem_number=7,
        problem_title="Echo",
        language_id=_LANGUAGE_ID,
        source_code="x",
        limits=ProblemLimits(time_limit_ms=1000, memory_limit_kb=65536, pids_limit=16, output_limit_in_bytes=65536),
        test_cases=(ArenaQueuedTestCase(test_case_id="tc-1", ordinal=1, input_data=b"1\n", expected_output=b"1\n"),),
    )


def _published_events(valkey: AsyncMock) -> list[ArenaVerdictEvent]:
    events: list[ArenaVerdictEvent] = []
    for call in valkey.publish.await_args_list:
        channel, payload = call.args
        assert channel == ARENA_RESULTS_CHANNEL
        events.append(ArenaVerdictEvent.model_validate_json(payload))
    return events


@pytest.mark.asyncio
async def test_compile_error_exit_publishes_arena_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The compile-error early return path publishes a CE ArenaVerdictEvent."""
    monkeypatch.setattr(
        job_module,
        "compile_submission",
        AsyncMock(return_value=SimpleNamespace(success=False, compile_log="boom", artifact_data=None)),
    )
    db = AsyncMock()
    valkey = AsyncMock()

    await process_arena_submission_job(
        submission=_submission(),
        db=db,
        valkey=valkey,
        pool_manager=AsyncMock(),
        language_registry=_REGISTRY,
        docker_client=SimpleNamespace(),
        executor=SimpleNamespace(),
        worker_id="worker-1",
        attempt_token="worker-1:attempt",
    )

    db.set_arena_judgment_done.assert_awaited_once()
    events = _published_events(valkey)
    assert len(events) == 1
    assert events[0].verdict == Verdict.CE.value
    assert events[0].submission_id == "submission-1"
    assert events[0].judgment_id == "judgment-1"


@pytest.mark.asyncio
async def test_normal_verdict_exit_publishes_arena_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """The normal verdict path publishes the aggregated ArenaVerdictEvent."""
    monkeypatch.setattr(
        job_module,
        "compile_submission",
        AsyncMock(return_value=SimpleNamespace(success=True, compile_log="", artifact_data=b"artifact")),
    )
    monkeypatch.setattr(
        job_module,
        "_run_repeated_test_case",
        AsyncMock(
            return_value=RepetitionCaseResult(
                verdict=Verdict.AC,
                total_wall_time_ms=12,
                peak_memory_kb=2048,
                peak_output_bytes=2,
                peak_pids=1,
                exit_code=0,
                exit_signal=None,
                stdout_excerpt=b"1\n",
                stderr_excerpt=b"",
            )
        ),
    )
    db = AsyncMock()
    valkey = AsyncMock()
    pool_manager = AsyncMock()
    pool_manager.acquire = AsyncMock(return_value="container-1")
    pool_manager.release = AsyncMock()

    await process_arena_submission_job(
        submission=_submission(),
        db=db,
        valkey=valkey,
        pool_manager=pool_manager,
        language_registry=_REGISTRY,
        docker_client=SimpleNamespace(),
        executor=SimpleNamespace(),
        worker_id="worker-1",
        attempt_token="worker-1:attempt",
    )

    db.set_arena_judgment_done.assert_awaited_once()
    events = _published_events(valkey)
    assert len(events) == 1
    assert events[0].verdict == Verdict.AC.value
    assert events[0].submission_id == "submission-1"


@pytest.mark.asyncio
async def test_contestant_watchdog_tle_does_not_contain_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Contestant silence finalizes normally and cannot disable an Arena problem."""
    interactive_result = InteractiveAttemptResult(
        classification=InteractiveVerdict(Verdict.TLE, False),
        contestant_exit_code=None,
        contestant_signal=None,
        validator_exit_code=None,
        validator_signal=None,
        transcript=InteractiveTranscript(
            lines=[TranscriptLine(direction="validator", line="53002399")],
            truncated=False,
        ),
        contestant_stderr_excerpt=b"",
        validator_stderr_excerpt=b"",
        contestant_output_bytes=0,
        crash_reason=None,
        watchdog_stalled_side="contestant",
    )
    monkeypatch.setattr(job_module, "prepare_custom_validator", AsyncMock(return_value=None))
    monkeypatch.setattr(
        job_module,
        "compile_submission",
        AsyncMock(return_value=SimpleNamespace(success=True, compile_log="", artifact_data=b"artifact")),
    )
    monkeypatch.setattr(
        job_module,
        "run_custom_validator_submission",
        AsyncMock(return_value=(interactive_result, None)),
    )
    db = AsyncMock()
    valkey = AsyncMock()

    await process_arena_submission_job(
        submission=_submission(),
        db=db,
        valkey=valkey,
        pool_manager=AsyncMock(),
        language_registry=_REGISTRY,
        docker_client=SimpleNamespace(),
        executor=SimpleNamespace(),
        worker_id="worker-1",
        attempt_token="worker-1:attempt",
    )

    db.set_arena_judgment_done.assert_awaited_once()
    assert db.set_arena_judgment_done.await_args.kwargs["verdict"] == Verdict.TLE
    db.contain_arena_validator_crash.assert_not_awaited()
    db.set_arena_judgment_failed.assert_not_awaited()
    events = _published_events(valkey)
    assert len(events) == 1
    assert events[0].verdict == Verdict.TLE.value


def _interactive_job_mocks(monkeypatch: pytest.MonkeyPatch, run: AsyncMock) -> None:
    prepared = SimpleNamespace(
        language=_REGISTRY[_LANGUAGE_ID],
        source_code="validator source",
        compile_result=SimpleNamespace(success=True, exit_code=0, artifact_data=b"validator", compile_log=""),
    )
    monkeypatch.setattr(job_module, "prepare_custom_validator", AsyncMock(return_value=prepared))
    monkeypatch.setattr(
        job_module,
        "compile_submission",
        AsyncMock(return_value=SimpleNamespace(success=True, compile_log="", artifact_data=b"artifact")),
    )
    monkeypatch.setattr(job_module, "run_custom_validator_submission", run)


async def _process(db: AsyncMock, valkey: AsyncMock) -> None:
    await process_arena_submission_job(
        submission=_submission(),
        db=db,
        valkey=valkey,
        pool_manager=AsyncMock(),
        language_registry=_REGISTRY,
        docker_client=SimpleNamespace(),
        executor=SimpleNamespace(),
        worker_id="worker-1",
        attempt_token="worker-1:attempt",
    )


@pytest.mark.asyncio
async def test_validator_failure_contains_the_problem_and_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A validator-attributable failure disables the problem and holds the trigger.

    The containment itself holds the triggering judgment, so the job writes no
    FAILED and publishes no verdict: nothing was judged.
    """
    failed = InteractiveAttemptResult(
        classification=InteractiveVerdict(None, True),
        contestant_exit_code=0,
        contestant_signal=None,
        validator_exit_code=None,
        validator_signal=11,
        transcript=None,
        contestant_stderr_excerpt=b"",
        validator_stderr_excerpt=b"",
        contestant_output_bytes=0,
        crash_reason=CustomValidatorCrashReason.SIGNAL,
    )
    _interactive_job_mocks(monkeypatch, AsyncMock(return_value=(failed, None)))
    remove_jobs = AsyncMock()
    monkeypatch.setattr(job_module, "_remove_contained_jobs", remove_jobs)
    db = AsyncMock()
    db.contain_arena_validator_crash.return_value = ["queued-1"]
    valkey = AsyncMock()

    await _process(db, valkey)

    db.contain_arena_validator_crash.assert_awaited_once()
    assert db.contain_arena_validator_crash.await_args.kwargs["validator_source"] == "validator source"
    remove_jobs.assert_awaited_once_with(valkey, ["queued-1"])
    db.set_arena_judgment_failed.assert_not_awaited()
    db.set_arena_judgment_done.assert_not_awaited()
    assert _published_events(valkey) == []


@pytest.mark.asyncio
async def test_local_interactive_failure_reaches_dispatch_without_containment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker-local failure propagates as operational, so one bad worker disables nothing."""
    failure = JudgeOperationalError(OperationalFailureReason.POOL_EXHAUSTED, "no containers")
    _interactive_job_mocks(monkeypatch, AsyncMock(side_effect=failure))
    db = AsyncMock()

    with pytest.raises(JudgeOperationalError) as raised:
        await _process(db, AsyncMock())

    assert raised.value is failure
    db.contain_arena_validator_crash.assert_not_awaited()
    db.set_arena_judgment_failed.assert_not_awaited()
