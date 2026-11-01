#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Regression tests for Arena infrastructure failures and worker cooldown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import docker.errors
import pytest
from _autojudge_worker_fakes import _FakeValkey, _uid

from autojudge.compiler import _sync_compile
from autojudge.operational import JudgeOperationalError, OperationalFailureReason
from autojudge.types import ArenaQueuedTestCase, ProblemLimits, QueuedArenaSubmission
from autojudge.worker_cooldown import OperationalCooldown
from shared.language_registry import default_language_registry
from shared.queue_schema import JobKind


async def test_arena_operational_failure_preserves_queue_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production dispatch must retain inflight metadata and avoid terminal FAILED."""
    from autojudge import dispatch

    job_id = _uid()
    valkey = _FakeValkey()
    valkey.data["judge:queue:inflight"] = [job_id]
    valkey.data[f"judge:job:{job_id}"] = {"job_kind": JobKind.ARENA_SUBMISSION}
    db = AsyncMock()
    db.get_arena_submission_for_judging.return_value = AsyncMock(submission_id="submission-1")
    db.record_arena_operational_failure.return_value = "retry"
    monkeypatch.setattr(
        dispatch,
        "process_arena_submission_job",
        AsyncMock(
            side_effect=JudgeOperationalError(
                OperationalFailureReason.DATABASE,
                "database unavailable",
            )
        ),
    )

    await dispatch.dispatch_job(
        job_id=job_id,
        job_kind=JobKind.ARENA_SUBMISSION,
        db=db,
        valkey=valkey,
        pool_manager=AsyncMock(),
        language_registry={},
        docker_client=AsyncMock(),
        executor=AsyncMock(),
        wid="worker-a",
    )

    db.record_arena_operational_failure.assert_awaited_once()
    db.set_arena_judgment_failed.assert_not_awaited()
    assert job_id in valkey.data["judge:queue:inflight"]
    assert f"judge:job:{job_id}" in valkey.data


async def test_cooldown_is_shared_bounded_and_resettable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated failures back off to the ceiling and success resets the sequence."""
    from autojudge import worker_cooldown

    now = 100.0
    monkeypatch.setattr(worker_cooldown.time, "monotonic", lambda: now)
    cooldown = OperationalCooldown(base_seconds=3, maximum_seconds=5)
    assert cooldown.note_failure() == 3
    assert cooldown.note_failure() == 5
    cooldown.note_success()
    assert cooldown.note_failure() == 3

    now = 104.0
    await asyncio.wait_for(cooldown.wait(asyncio.Event()), timeout=0.1)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (docker.errors.ImageNotFound("missing"), OperationalFailureReason.MISSING_IMAGE),
        (docker.errors.APIError("daemon unavailable"), OperationalFailureReason.DOCKER),
    ],
)
def test_compile_container_failures_are_operational(failure: Exception, reason: OperationalFailureReason) -> None:
    """Docker failures cannot be converted into contestant compile errors."""
    language = next(iter(default_language_registry().values()))
    client = SimpleNamespace(containers=SimpleNamespace(run=lambda **_kwargs: (_ for _ in ()).throw(failure)))

    with pytest.raises(JudgeOperationalError) as exc_info:
        _sync_compile(language, client, b"source", "/sandbox/source", "submission-1")

    assert exc_info.value.reason == reason


async def test_active_arena_validator_compile_failure_is_operational(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The active revision already compiled once, so failing now is this worker's problem.

    It must reach the bounded retry/hold path instead of disabling the problem,
    and nothing contestant-visible is written: the compile log only reaches the
    worker log through the operational error's message.
    """
    from autojudge import arena_submission_job

    language_registry = default_language_registry()
    language_id = next(iter(language_registry))
    submission = QueuedArenaSubmission(
        judgment_id="judgment-1",
        submission_id="submission-1",
        user_id="user-1",
        problem_id="problem-1",
        problem_number=1,
        problem_title="Problem",
        language_id=language_id,
        source_code="source",
        limits=ProblemLimits(1000, 65536, 16, 65536),
        test_cases=(ArenaQueuedTestCase("case-1", 1, b"", b""),),
    )
    monkeypatch.setattr(
        arena_submission_job,
        "prepare_custom_validator",
        AsyncMock(
            return_value=SimpleNamespace(
                language=language_registry[language_id],
                source_code="validator source",
                compile_result=SimpleNamespace(
                    success=False, exit_code=137, artifact_data=None, compile_log="secret compiler path"
                ),
            )
        ),
    )
    db = AsyncMock()

    with pytest.raises(JudgeOperationalError) as exc_info:
        await arena_submission_job.process_arena_submission_job(
            submission=submission,
            db=db,
            valkey=AsyncMock(),
            pool_manager=AsyncMock(),
            language_registry=language_registry,
            docker_client=AsyncMock(),
            executor=AsyncMock(),
            worker_id="worker-1",
            attempt_token="attempt-1",
        )

    assert exc_info.value.reason == OperationalFailureReason.VALIDATOR_COMPILE
    db.contain_arena_validator_crash.assert_not_awaited()
    db.set_arena_judgment_failed.assert_not_awaited()
    db.set_arena_judgment_done.assert_not_awaited()
