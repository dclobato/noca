#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Tests for Arena application startup wiring."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import arena.main as main_module
from shared.services.judge_diagnostics_retention import RetentionDomain


class _FakeEngine:
    async def dispose(self) -> None:
        """Dispose fake engine."""
        return None


class _FakeValkeyRuntime:
    def __init__(self, *, valkey_url: str, healthcheck_interval_s: int) -> None:
        self.valkey_url = valkey_url
        self.healthcheck_interval_s = healthcheck_interval_s

    async def start(self) -> None:
        """Start fake runtime."""
        return None

    async def stop(self) -> None:
        """Stop fake runtime."""
        return None

    async def mget(self, keys: list[str]) -> list[str | None]:
        """Return empty fake scheduler metadata."""
        return [None for _key in keys]


class _FakeRevocationStore:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    def close(self) -> None:
        """Close fake revocation store."""
        return None


class _FakeDisposableEmailService:
    def __init__(self, runtime: object) -> None:
        self.runtime = runtime

    async def start(self) -> None:
        """Start without scheduling a domain-list refresh."""
        return None

    async def stop(self) -> None:
        """Stop fake disposable email service."""
        return None


class _FakeJWTService:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeEmailService:
    delivery_mode = "queue"

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeImageProcessingService:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeSchedulerMetadataRuntime:
    def __init__(self, values: list[str | None]) -> None:
        self.values = values

    async def mget(self, keys: list[str]) -> list[str | None]:
        """Return fake scheduler metadata."""
        return self.values


class _FakeSecretsConfig:
    @classmethod
    def from_environment(cls) -> _FakeSecretsConfig:
        """Build fake secrets config."""
        return cls()


class _FakeSecretsManager:
    def __init__(self, config: _FakeSecretsConfig) -> None:
        self.config = config

    def get_active_version(self) -> str:
        """Return fake active version."""
        return "test"


def _configure_lifespan_mocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch external services used by Arena lifespan startup."""
    monkeypatch.setattr(main_module, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(main_module, "wait_for_db", AsyncMock())
    monkeypatch.setattr(main_module, "wait_for_valkey", AsyncMock())
    monkeypatch.setattr(main_module, "wait_for_mailer", AsyncMock())
    monkeypatch.setattr(main_module, "validate_crypto_environment", lambda: None)
    monkeypatch.setattr(main_module, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "SecretsConfig", _FakeSecretsConfig)
    monkeypatch.setattr(main_module, "SecretsManager", _FakeSecretsManager)
    monkeypatch.setattr(main_module, "init_encrypted_string", lambda manager: None)
    monkeypatch.setattr(main_module, "create_engine", lambda db_url: _FakeEngine())
    monkeypatch.setattr(main_module, "create_session_factory", lambda engine: object())
    monkeypatch.setattr(
        main_module,
        "create_arena_valkey_runtime",
        lambda *, healthcheck_interval_s: _FakeValkeyRuntime(
            valkey_url=main_module.settings.valkey_url,
            healthcheck_interval_s=healthcheck_interval_s,
        ),
    )
    monkeypatch.setattr(main_module, "ValkeyRevocationStore", _FakeRevocationStore)
    monkeypatch.setattr(main_module, "JWTService", _FakeJWTService)
    monkeypatch.setattr(main_module, "DisposableEmailService", _FakeDisposableEmailService)
    monkeypatch.setattr(main_module, "load_token_config_from_dict", lambda config: config)
    monkeypatch.setattr(main_module, "EmailService", _FakeEmailService)
    monkeypatch.setattr(main_module, "ImageProcessingService", _FakeImageProcessingService)
    monkeypatch.setattr(main_module, "ensure_sem_afiliacao", AsyncMock())
    monkeypatch.setattr(main_module, "rebuild_user_throttle_hash_index", AsyncMock())


@pytest.mark.asyncio
async def test_arena_jwt_issuer_follows_app_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arena JWT issuer must come from NOCA_ARENA_APP_NAME."""
    _configure_lifespan_mocks(monkeypatch)
    monkeypatch.setattr(main_module.settings, "APP_NAME", "custom-arena")

    async with main_module.lifespan(main_module.app):
        jwt_service = main_module.app.state.jwt_service

    assert jwt_service.kwargs["config"]["JWTSERVICE_ISSUER"] == "custom-arena"


@pytest.mark.asyncio
async def test_arena_image_service_uses_configured_avatar_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arena image service must honor NOCA_IMAGE_AVATAR_SIZE."""
    _configure_lifespan_mocks(monkeypatch)
    monkeypatch.setattr(main_module.settings, "IMAGE_AVATAR_SIZE", 64)

    async with main_module.lifespan(main_module.app):
        image_service = main_module.app.state.image_service

    assert image_service.kwargs["config"].avatar_size == 64


@pytest.mark.asyncio
async def test_arena_starts_the_judge_diagnostics_reaper_for_arena_judgments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arena prunes the history of Arena judgments only, with no Contest report to rotate (#358)."""
    _configure_lifespan_mocks(monkeypatch)
    monkeypatch.setattr(main_module.settings, "JUDGE_DIAGNOSTICS_RETENTION_DAYS", 45)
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
    assert captured["session_factory"] is main_module.app.state.arena_db_session
    assert captured["domains"] == [RetentionDomain.ARENA]
    assert captured["retention_days"] == 45
    assert "valkey" not in captured


@pytest.mark.asyncio
async def test_rating_metadata_poller_reads_worker_published_values() -> None:
    """Arena poller must mirror rating worker metadata from Valkey into app state."""
    next_update = datetime.now(UTC).isoformat()
    app = SimpleNamespace(
        state=SimpleNamespace(
            valkey_runtime=_FakeSchedulerMetadataRuntime([next_update, "15 minutes", "7.5"]),
        ),
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(main_module._next_rating_update_poller(app, stop_event))

    for _ in range(20):
        if getattr(app.state, "rating_interval_text", None) == "15 minutes":
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("rating metadata was not mirrored into Arena app state")

    stop_event.set()
    await task

    assert app.state.next_rating_update == datetime.fromisoformat(next_update)
    assert app.state.affiliation_rating_factor == "7.5"


def test_ai_usage_router_is_registered_on_the_app() -> None:
    """The AI usage router lives in its own module, so importing it is not enough.

    Both names must resolve on the production app; a missing include_router
    would otherwise only surface as a NoMatchFound when the page renders.
    """
    names = {route.name for route in main_module.app.routes if getattr(route, "name", None)}

    assert "arena_admin_dashboard_ai_usage" in names
    assert "arena_admin_dashboard_ai_review_requeue" in names
