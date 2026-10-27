#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""``dispatch_job`` closes the interactive history only after the whole job (#339)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from _autojudge_worker_fakes import _FakeValkey, _uid

from autojudge import dispatch as dispatch_module
from autojudge.types import JudgmentOwnershipLost
from shared.queue_schema import JobKind


async def _dispatch(job_kind: str, db: AsyncMock) -> None:
    await dispatch_module.dispatch_job(
        job_id=_uid(),
        job_kind=job_kind,
        db=db,
        valkey=_FakeValkey(),
        pool_manager=AsyncMock(),
        language_registry={},
        docker_client=AsyncMock(),
        executor=AsyncMock(),
        wid="worker-a",
    )


@pytest.mark.parametrize(
    ("raised", "outcome"),
    [(None, "finished"), (JudgmentOwnershipLost("taken over"), "ownership_lost"), (RuntimeError("boom"), "error")],
)
async def test_the_dispatch_closes_after_the_job_with_its_outcome(
    monkeypatch: pytest.MonkeyPatch, raised: Exception | None, outcome: str
) -> None:
    events: list[str] = []

    async def process(**kwargs: object) -> None:
        # The owner's terminal write happens inside the job.
        events.append("terminal write")
        if raised is not None:
            raise raised

    db = AsyncMock()
    db.close_judge_dispatch.side_effect = lambda token, outcome: events.append(f"close {outcome}")
    monkeypatch.setattr(dispatch_module, "process_submission_job", process)

    await _dispatch(JobKind.SUBMISSION, db)

    assert events[0] == "terminal write"
    assert events[-1] == f"close {outcome}"
    token = db.close_judge_dispatch.await_args.args[0]
    assert token.startswith("worker-a:")


async def test_a_failed_history_close_does_not_change_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    db = AsyncMock()
    db.close_judge_dispatch.side_effect = OSError("database unreachable")
    monkeypatch.setattr(dispatch_module, "process_submission_job", AsyncMock())

    await _dispatch(JobKind.SUBMISSION, db)

    db.set_judgment_failed.assert_not_awaited()


async def test_jobs_that_never_run_the_interactive_flow_leave_the_history_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = AsyncMock()
    monkeypatch.setattr(dispatch_module, "process_profiling_job", AsyncMock())

    await _dispatch(JobKind.PROFILING, db)

    db.close_judge_dispatch.assert_not_awaited()
