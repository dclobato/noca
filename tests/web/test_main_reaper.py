#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import web.main as main_module
from shared.services.judge_diagnostics_retention import RetentionDomain


class _FakeEngine:
    async def dispose(self) -> None:
        return None


class _FakeJWTService:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeAuthService:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeImageService:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeValkeyRuntime:
    def __init__(self, *, valkey_url: str, healthcheck_interval_s: int) -> None:
        self.valkey_url = valkey_url
        self.healthcheck_interval_s = healthcheck_interval_s
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def _configure_common_monkeypatches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_module, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(main_module, "wait_for_db", AsyncMock())
    monkeypatch.setattr(main_module, "wait_for_valkey", AsyncMock())
    monkeypatch.setattr(main_module, "wait_for_mailer", AsyncMock())
    monkeypatch.setattr(main_module, "create_engine", lambda: _FakeEngine())
    monkeypatch.setattr(main_module, "create_session_factory", lambda engine: object())
    monkeypatch.setattr(main_module, "JWTService", _FakeJWTService)
    monkeypatch.setattr(main_module, "load_token_config_from_dict", lambda config: config)
    monkeypatch.setattr(main_module, "AuthenticationService", _FakeAuthService)
    monkeypatch.setattr(main_module, "ImageProcessingService", _FakeImageService)
    monkeypatch.setattr(main_module, "ValkeyRuntime", _FakeValkeyRuntime)
    monkeypatch.setattr(main_module.settings, "ENABLE_TASK_REAPER", False)
    monkeypatch.setattr(main_module.settings, "SECURITY_EVENTS_RETENTION_DAYS", 0)
    monkeypatch.setattr(main_module.settings, "JUDGE_DIAGNOSTICS_RETENTION_DAYS", 0)


@pytest.mark.asyncio
async def test_lifespan_does_not_start_reaper_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_common_monkeypatches(monkeypatch)
    monkeypatch.setattr(main_module.settings, "ENABLE_CLARIFICATION_REAPER", False)

    created_task_names: list[str | None] = []
    original_create_task = main_module.asyncio.create_task

    def _spy_create_task(coro, *, name=None):  # type: ignore[no-untyped-def]
        created_task_names.append(name)
        return original_create_task(coro, name=name)

    monkeypatch.setattr(main_module.asyncio, "create_task", _spy_create_task)

    async with main_module.lifespan(main_module.app):
        assert main_module.app.state.valkey_runtime.started is True
        assert main_module.app.state.clarification_reaper_task is None

    # The always-on worker-presence heartbeat is the only task allowed here.
    assert created_task_names == ["worker-presence-loop"]
    assert main_module.app.state.valkey_runtime.stopped is True


@pytest.mark.asyncio
async def test_lifespan_starts_reaper_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_common_monkeypatches(monkeypatch)
    monkeypatch.setattr(main_module.settings, "ENABLE_CLARIFICATION_REAPER", True)
    monkeypatch.setattr(main_module.settings, "CLARIFICATION_REAPER_INTERVAL_SECONDS", 180)

    captured: dict[str, object] = {}

    async def _fake_run_clarification_reaper(
        session_factory: object,
        poll_interval_seconds: int,
        stop_event: asyncio.Event,
        logger: object,
    ) -> None:
        captured["session_factory"] = session_factory
        captured["poll_interval_seconds"] = poll_interval_seconds
        captured["stop_event"] = stop_event
        captured["logger"] = logger
        await stop_event.wait()

    monkeypatch.setattr(main_module, "run_clarification_reaper", _fake_run_clarification_reaper)

    async with main_module.lifespan(main_module.app):
        assert main_module.app.state.valkey_runtime.started is True
        task = main_module.app.state.clarification_reaper_task
        assert task is not None
        await asyncio.sleep(0)

    assert captured["poll_interval_seconds"] == 180
    assert captured["session_factory"] is main_module.app.state.db_session
    assert isinstance(captured["stop_event"], asyncio.Event)
    assert main_module.app.state.valkey_runtime.stopped is True


@pytest.mark.asyncio
async def test_lifespan_starts_the_session_lock_reaper_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session-lock reaper is opt-in like the others, and wired the same way.

    Its default is `false` deliberately: the stale binding it releases only
    arises when a contest is re-run by moving its start time, and the invariant
    above -- that nothing but the worker-presence heartbeat starts unasked --
    holds for it too.
    """
    _configure_common_monkeypatches(monkeypatch)
    monkeypatch.setattr(main_module.settings, "ENABLE_SESSION_LOCK_REAPER", True)
    monkeypatch.setattr(main_module.settings, "SESSION_LOCK_REAPER_INTERVAL_SECONDS", 180)

    captured: dict[str, object] = {}

    async def _fake_run_session_lock_reaper(
        session_factory: object,
        poll_interval_seconds: int,
        stop_event: asyncio.Event,
        logger: object,
    ) -> None:
        captured["session_factory"] = session_factory
        captured["poll_interval_seconds"] = poll_interval_seconds
        captured["stop_event"] = stop_event
        await stop_event.wait()

    monkeypatch.setattr(main_module, "run_session_lock_reaper", _fake_run_session_lock_reaper)

    async with main_module.lifespan(main_module.app):
        task = main_module.app.state.session_lock_reaper_task
        assert task is not None
        await asyncio.sleep(0)

    assert captured["poll_interval_seconds"] == 180
    assert captured["session_factory"] is main_module.app.state.db_session
    assert main_module.app.state.session_lock_reaper_task is not None


def test_the_session_lock_reaper_is_off_by_default() -> None:
    """Pins the default itself, not just the wiring.

    The test above asserts that only the worker-presence heartbeat starts
    unasked; that invariant holds only while every reaper's default is off, so
    the default is pinned here rather than left to be caught indirectly.
    """
    assert main_module.settings.ENABLE_SESSION_LOCK_REAPER is False


@pytest.mark.asyncio
async def test_lifespan_starts_the_judge_diagnostics_reaper_for_contest_and_solution_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Web prunes the history of Contest judgments and solution tests, and rotates Contest reports (#358)."""
    _configure_common_monkeypatches(monkeypatch)
    monkeypatch.setattr(main_module.settings, "ENABLE_CLARIFICATION_REAPER", False)
    monkeypatch.setattr(main_module.settings, "JUDGE_DIAGNOSTICS_RETENTION_DAYS", 90)
    monkeypatch.setattr(main_module.settings, "JUDGE_DIAGNOSTICS_REAPER_INTERVAL_SECONDS", 7200)
    captured: dict[str, object] = {}

    def _fake_start(session_factory: object, **kwargs: object) -> asyncio.Task[None]:
        captured.update(kwargs, session_factory=session_factory)
        stop_event = kwargs["stop_event"]
        assert isinstance(stop_event, asyncio.Event)
        return asyncio.ensure_future(stop_event.wait())  # type: ignore[return-value]

    monkeypatch.setattr(main_module, "start_judge_diagnostics_reaper", _fake_start)

    async with main_module.lifespan(main_module.app):
        task = main_module.app.state.judge_diagnostics_reaper_task
        assert task is not None and not task.done()

    assert task.done()
    assert captured["session_factory"] is main_module.app.state.db_session
    assert captured["domains"] == [RetentionDomain.CONTEST, RetentionDomain.SOLUTION_TEST]
    assert captured["retention_days"] == 90
    assert captured["poll_interval_seconds"] == 7200
    assert captured["valkey"] is main_module.app.state.valkey_runtime
