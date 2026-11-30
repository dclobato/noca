#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Rejudge history uses shared database state for live scoreboards and reveals."""

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from animator.config import settings
from animator.models.responses import ScoreboardSnapshotResponse
from animator.models.reveal_session import MedalCutoffs
from animator.services import control_service
from animator.services.contest_feed_service import build_snapshot_response_cached
from animator.services.event_stream_service import EVENT_SCOREBOARD_REFRESH, AnimatorEventStream
from animator.services.rejudge_reveal import (
    RevealRejudgePendingError,
    StaleRevealGenerationError,
    _reconcile_scopes,
)
from animator.services.rejudge_watch import watch_scoreboard_rejudges
from animator.services.reveal_session_store import RevealSessionStore
from animator.services.reveal_store_records import REJUDGE_RESTART_NOTICE
from shared.contest_events import ContestEventKind, ContestEventReasonCategory
from shared.db_schema import judging_fixes
from shared.services.valkey_service.revelation import reveal_controller_key
from tests.animator._fake_reveal_store import FakeRevealStoreClient
from tests.animator.test_control_routes import _auth, _build_app, _client, _seed
from tests.animator.test_event_stream_service import _FakeRuntime
from tests.animator.test_reveal_dataset_cache import _harness
from web.models import Contest, ContestEvent, Problem, UberAdmin
from web.services.contest_event_service import record_contest_event
from web.services.judging_service.rejudge_lifecycle import announce_started
from web.services.judging_service.rejudge_settlement import settle_ordinary_rejudges

pytestmark = pytest.mark.asyncio


async def _started(session: AsyncSession, contest: Contest, actor: UberAdmin) -> ContestEvent:
    """Store a fix and its outstanding state as a single transaction."""
    problem_id = await session.scalar(
        select(Problem.id).where(Problem.contest_id == contest.id).order_by(Problem.ordinal)
    )
    started = await record_contest_event(
        session,
        contest,
        ContestEventKind.JUDGING_FIX_STARTED,
        actor=actor,
        problem_id=problem_id,
        reason_category=ContestEventReasonCategory.VALIDATOR,
        reason="Fix expected input handling.",
        public={"submission_count": 1},
    )
    assert started and problem_id
    await session.execute(insert(judging_fixes).values(event_id=started.id, problem_id=problem_id, generation=1))
    await session.commit()
    return started


async def _finish(session: AsyncSession, contest: Contest, started: ContestEvent) -> None:
    """Write the committed completion and delete the active state."""
    await record_contest_event(
        session,
        contest,
        ContestEventKind.JUDGING_FIX_COMPLETED,
        actor=None,
        problem_id=started.problem_id,
        reason_category=ContestEventReasonCategory.VALIDATOR,
        reason=started.reason,
        public=started.payload["public"],
        caused_by=started,
    )
    await session.execute(delete(judging_fixes).where(judging_fixes.c.event_id == started.id))
    await session.commit()


async def test_scoreboard_backlog_is_seeded_and_refreshes_live_after_contest(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """An ended board receives both committed transitions and a durable late-join history."""
    harness = await _harness(session, uberadmin)
    contest = await session.get(Contest, harness.contest.id)
    assert contest and contest.is_past
    factories = async_sessionmaker(session.bind, expire_on_commit=False)
    stream = AnimatorEventStream(_FakeRuntime([]), on_contest_changed=harness.cache.invalidate_contest)
    # The detached record was loaded before an early start. The nudge must
    # use the current database schedule rather than that cached start time.
    channel = stream.register(replace(harness.contest, start_time=datetime.now(UTC) + timedelta(hours=1)))

    async def snapshot() -> ScoreboardSnapshotResponse:
        return (await build_snapshot_response_cached(session, harness.contest, cache=harness.cache))[0]

    assert (await snapshot()).judging_updates == []
    task = asyncio.create_task(watch_scoreboard_rejudges(factories, stream, interval_seconds=0.01))
    try:
        started = await _started(session, contest, uberadmin)
        assert (await asyncio.wait_for(channel.get(), 2)).event == EVENT_SCOREBOARD_REFRESH
        active = await snapshot()
        assert active.rejudging_labels == ["A"]
        assert active.judging_updates[0].status == "Started"
        await _finish(session, contest, started)
        assert (await asyncio.wait_for(channel.get(), 2)).event == EVENT_SCOREBOARD_REFRESH
        complete = await snapshot()
        assert complete.judging_revision > active.judging_revision
        assert complete.rejudging_labels == []
        assert [update.status for update in complete.judging_updates] == ["Completed"]
        assert all("UberAdmin" in update.actor for update in complete.judging_updates)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async with factories() as new_session:
        late, _ = await build_snapshot_response_cached(
            new_session,
            harness.contest,
            site_id=harness.ceremony.site_a,
            cutoffs=MedalCutoffs(gold=1, silver=1, bronze=1),
            now=datetime.now(UTC),
        )
    assert late.judging_updates == complete.judging_updates


async def test_ticker_keeps_the_batch_start_until_every_problem_completes(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """Partial and overlapping rejudges only retire their own finished start."""
    harness = await _harness(session, uberadmin)
    contest = await session.get(Contest, harness.contest.id)
    assert contest is not None
    first, second = (
        await session.scalars(
            select(Problem).where(Problem.contest_id == contest.id).order_by(Problem.ordinal).limit(2)
        )
    ).all()
    separate_fix = await _started(session, contest, uberadmin)
    batch = await record_contest_event(
        session,
        contest,
        ContestEventKind.REJUDGE_RECOVERY_BATCH,
        actor=uberadmin,
        public={
            "problems": [{"letter": "A", "title": first.title}, {"letter": "B", "title": second.title}],
            "recovered_count": 2,
        },
        staff={"batch_id": "test-batch", "problem_ids": [first.id, second.id]},
    )
    assert batch is not None
    await announce_started(session, contest, batch, [first, second])
    await session.commit()

    async def updates() -> dict[str, str]:
        snapshot, _ = await build_snapshot_response_cached(session, harness.contest, cache=harness.cache)
        return {update.id: update.status for update in snapshot.judging_updates}

    assert await updates() == {batch.id: "Started", separate_fix.id: "Started"}

    await settle_ordinary_rejudges(session, first.id)
    await session.commit()
    partial = await updates()
    assert {event_id for event_id, status in partial.items() if status == "Started"} == {batch.id, separate_fix.id}
    assert list(partial.values()).count("Completed") == 1

    await settle_ordinary_rejudges(session, second.id)
    await session.commit()
    final = await updates()
    assert {event_id for event_id, status in final.items() if status == "Started"} == {separate_fix.id}
    assert list(final.values()).count("Completed") == 2


async def test_completion_restarts_each_existing_scope_and_fences_old_commands(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """The durable completion is reconciled without any snapshot or SSE client."""
    harness = await _harness(session, uberadmin)
    contest = await session.get(Contest, harness.contest.id)
    assert contest
    site_a = harness.ceremony.site_a
    site_b = harness.ceremony.site_b
    await harness.run("start")
    await harness.run("step")
    await harness.run("start", site_id=site_a)
    before = await harness.generation()
    site_before = await harness.generation(site_a)
    started = await _started(session, contest, uberadmin)
    await _finish(session, contest, started)

    with pytest.raises(RevealRejudgePendingError):
        await control_service.load_projection(
            session, harness.store, harness.contest, site_id=None, cache=harness.cache
        )
    with pytest.raises(RevealRejudgePendingError):
        await harness.run("step")

    factories = async_sessionmaker(session.bind, expire_on_commit=False)
    scopes = {contest.id: {None, site_a, site_b}}
    harness.valkey.unavailable = True
    await _reconcile_scopes(factories, harness.store, harness.cache, scopes)
    harness.valkey.unavailable = False
    assert await harness.generation() == before
    harness.valkey.publish_ok = False  # Durable state still wins if the nudge is missed.
    await _reconcile_scopes(factories, harness.store, harness.cache, scopes)
    projection = await control_service.load_projection(
        session, harness.store, harness.contest, site_id=None, cache=harness.cache
    )
    assert projection.restart_notice and "rejudge completed" in projection.restart_notice
    assert projection.state.dataset_generation != before
    assert projection.state.reveal_log == ()
    assert await harness.generation(site_a) != site_before
    assert await harness.store.load(contest.id, site_b) is None

    saved = await harness.generation()
    await _reconcile_scopes(factories, harness.store, harness.cache, scopes)
    assert await harness.generation() == saved
    for old_generation in (None, before):
        with pytest.raises(StaleRevealGenerationError):
            await control_service.execute_command(
                session,
                harness.store,
                harness.contest,
                controller_id="controller-test-0001",
                site_id=None,
                command="step",
                expected_generation=old_generation,
            )
    result = await control_service.execute_command(
        session,
        harness.store,
        harness.contest,
        controller_id="controller-test-0001",
        site_id=None,
        command="step",
        expected_generation=saved,
    )
    assert result.transition.state.dataset_generation == saved


async def test_control_refusals_and_lease_across_restart(
    session: AsyncSession, uberadmin: UberAdmin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Map pending and stale generations to HTTP while keeping the operator's lease."""
    monkeypatch.setattr(settings, "ENABLE_CONTROL", True)
    fixture = await _seed(session, uberadmin)
    contest = await session.get(Contest, fixture.ceremony.contest_id)
    assert contest
    valkey = FakeRevealStoreClient()
    store = RevealSessionStore(valkey, ttl_margin_seconds=3600)
    app = _build_app(session.bind, valkey)
    headers = _auth(fixture.global_token)
    controller_key = reveal_controller_key(contest.id, "global")

    async with _client(app) as client:
        claimed = await client.post(f"{fixture.url}/controller-lease/claim", headers=headers)
        assert claimed.status_code == 200
        started = await client.post(f"{fixture.url}/start-reveal", headers=headers, json={"site_id": None})
        assert started.status_code == 200
        old_generation = started.json()["dataset_generation"]
        old_headers = {**headers, "X-Animator-Dataset-Generation": old_generation}

        fix = await _started(session, contest, uberadmin)
        await _finish(session, contest, fix)
        pending_state = await client.get(f"{fixture.url}/state", headers=headers)
        pending_step = await client.post(f"{fixture.url}/step", headers=old_headers)
        for response in (pending_state, pending_step):
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "1"

        await _reconcile_scopes(app.state.db_session, store, app.state.feed_cache, {contest.id: {None}})
        assert valkey.strings[controller_key] == headers["X-Animator-Controller-Id"]
        renewed = await client.post(f"{fixture.url}/controller-lease/heartbeat", headers=headers)
        competing = await client.post(
            f"{fixture.url}/controller-lease/claim",
            headers={**headers, "X-Animator-Controller-Id": "controller-test-0002"},
        )
        assert renewed.status_code == 200
        assert competing.status_code == 409

        stale = await client.post(f"{fixture.url}/step", headers=old_headers)
        assert stale.status_code == 409
        assert REJUDGE_RESTART_NOTICE in stale.json()["detail"]
        assert "Retry-After" not in stale.headers

        state = await client.get(f"{fixture.url}/state", headers=headers)
        assert state.status_code == 200
        assert state.json()["dataset_generation"] != old_generation


async def test_reconciler_recovers_when_the_completion_revision_returns_to_zero(
    session: AsyncSession, uberadmin: UberAdmin
) -> None:
    """A durable rollback must not leave a newer Valkey sidecar stuck at HTTP 503."""
    harness = await _harness(session, uberadmin)
    contest = await session.get(Contest, harness.contest.id)
    assert contest
    started = await _started(session, contest, uberadmin)
    await _finish(session, contest, started)
    await harness.run("start")
    old_generation = await harness.generation()

    await session.execute(delete(ContestEvent).where(ContestEvent.caused_by_event_id == started.id))
    await session.commit()
    with pytest.raises(RevealRejudgePendingError):
        await control_service.load_projection(session, harness.store, harness.contest, site_id=None)

    factories = async_sessionmaker(session.bind, expire_on_commit=False)
    await _reconcile_scopes(factories, harness.store, harness.cache, {contest.id: {None}})
    record = await harness.store.load_record(contest.id, None)
    assert record is not None and record.revision == 0
    assert record.state.dataset_generation != old_generation
    assert (
        await control_service.load_projection(session, harness.store, harness.contest, site_id=None)
    ).state == record.state
