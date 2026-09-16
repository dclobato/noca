#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Who hears about a retirement or a purge, and how often.

A manager running several sets off one problem gets one email, not one per set,
and retirement -- which leaves existing assignments working -- does not reopen a
term that finished months ago in its managers' inboxes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from arena.services.admin_problem_lifecycle_notification_service import email_affected_managers
from arena.services.admin_problem_lifecycle_service import ProblemLifecycleImpact, ProblemSetImpact

NOW = datetime.now(UTC)


def _set_impact(
    *,
    set_id: str,
    manager_id: str,
    manager_email: str,
    deadline: datetime | None,
) -> ProblemSetImpact:
    return ProblemSetImpact(
        set_id=set_id,
        set_name=f"Set {set_id}",
        class_id=f"class-{set_id}",
        class_name=f"Class {set_id}",
        manager_id=manager_id,
        manager_name=f"Manager {manager_id}",
        manager_email=manager_email,
        starts_on=None,
        deadline=deadline,
        membership_frozen_at=None,
    )


def _impact(sets: tuple[ProblemSetImpact, ...]) -> ProblemLifecycleImpact:
    return ProblemLifecycleImpact(
        problem_id="problem-1",
        arena_number=42,
        title="Sorting Hat",
        artifact_generation=1,
        enabled=False,
        retired_at=NOW,
        submission_count=0,
        judgment_count=0,
        nonterminal_judgment_count=0,
        ai_job_count=0,
        nonterminal_ai_job_count=0,
        validation_pending=False,
        dependent_counts=(),
        sets=sets,
    )


def _email_service() -> Any:
    return MagicMock(send_email=AsyncMock(return_value=MagicMock(success=True)))


@pytest.mark.asyncio
async def test_one_manager_with_several_sets_is_emailed_once() -> None:
    impact = _impact(
        (
            _set_impact(set_id="a", manager_id="m1", manager_email="m1@test.example", deadline=NOW + timedelta(days=5)),
            _set_impact(set_id="b", manager_id="m1", manager_email="m1@test.example", deadline=NOW + timedelta(days=9)),
            _set_impact(set_id="c", manager_id="m2", manager_email="m2@test.example", deadline=NOW + timedelta(days=5)),
        )
    )
    email_service = _email_service()

    await email_affected_managers(
        impact,
        event="retired",
        problem_url="http://testserver/problems/42",
        email_service=email_service,
        actor_key="user:admin",
    )

    recipients = [call.kwargs["to_email"] for call in email_service.send_email.await_args_list]
    assert sorted(recipients) == ["m1@test.example", "m2@test.example"]
    both_sets = next(
        call.kwargs["text_body"]
        for call in email_service.send_email.await_args_list
        if call.kwargs["to_email"] == "m1@test.example"
    )
    assert "Set a" in both_sets and "Set b" in both_sets, "one email names every affected set"


@pytest.mark.asyncio
async def test_retirement_skips_the_manager_of_a_finished_assignment() -> None:
    impact = _impact(
        (
            _set_impact(
                set_id="past",
                manager_id="m1",
                manager_email="past@test.example",
                deadline=NOW - timedelta(days=30),
            ),
            _set_impact(
                set_id="future",
                manager_id="m2",
                manager_email="future@test.example",
                deadline=NOW + timedelta(days=3),
            ),
        )
    )
    email_service = _email_service()

    await email_affected_managers(
        impact,
        event="retired",
        problem_url="http://testserver/problems/42",
        email_service=email_service,
        actor_key="user:admin",
        active_future_only=True,
    )

    recipients = [call.kwargs["to_email"] for call in email_service.send_email.await_args_list]
    assert recipients == ["future@test.example"]


@pytest.mark.asyncio
async def test_a_purge_reaches_every_manager_including_closed_terms() -> None:
    """Purge destroys history a finished term still displays, so its manager hears about it."""
    impact = _impact(
        (
            _set_impact(
                set_id="past",
                manager_id="m1",
                manager_email="past@test.example",
                deadline=NOW - timedelta(days=30),
            ),
        )
    )
    email_service = _email_service()

    await email_affected_managers(
        impact,
        event="purged",
        problem_url=None,
        email_service=email_service,
        actor_key="user:admin",
    )

    assert [call.kwargs["to_email"] for call in email_service.send_email.await_args_list] == ["past@test.example"]


@pytest.mark.asyncio
async def test_a_failing_email_provider_does_not_break_the_completed_operation() -> None:
    """The database work already committed; a mail outage cannot undo it."""
    impact = _impact(
        (_set_impact(set_id="a", manager_id="m1", manager_email="m1@test.example", deadline=NOW + timedelta(days=1)),)
    )
    email_service = MagicMock(send_email=AsyncMock(side_effect=RuntimeError("smtp down")))

    await email_affected_managers(
        impact,
        event="retired",
        problem_url="http://testserver/problems/42",
        email_service=email_service,
        actor_key="user:admin",
    )

    assert email_service.send_email.await_count == 1
