#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Renderer worker settings.

The renderer deliberately reads no database settings: it hosts a real Chromium
over author-supplied content, so it holds nothing but a Valkey connection and
the spool directory it renders from.
"""

import logging
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.enumerations import Environment


class Settings(BaseSettings):
    """Renderer worker runtime configuration."""

    model_config = SettingsConfigDict(
        env_prefix="NOCA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ------------------------------------------------------------------
    # Application
    # ------------------------------------------------------------------
    ENVIRONMENT: Environment = Field(
        default=Environment.DEVELOPMENT,
        description="Runtime environment ('development' or 'production')",
    )
    LOG_LEVEL: str | None = Field(
        default=None,
        description=(
            "Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL). "
            "When unset, falls back to DEBUG in development and INFO in production."
        ),
    )

    # ------------------------------------------------------------------
    # Valkey
    # ------------------------------------------------------------------
    VALKEY_SERVER: str | None = Field(default="127.0.0.1", description="Valkey/Redis host")
    VALKEY_PORT: int = Field(default=6379, gt=0, le=65535, description="Valkey port (1-65535)")
    VALKEY_DB: int = Field(default=0, ge=0, description="Valkey logical database index")
    VALKEY_USER: str | None = Field(default=None, description="Valkey ACL username")
    VALKEY_PASSWORD: str | None = Field(default=None, description="Valkey password")
    VALKEY_HEALTHCHECK_INTERVAL_SECONDS: int = Field(
        default=5,
        ge=1,
        le=300,
        description="Valkey ping/reconnect interval in seconds",
    )
    STARTUP_TIMEOUT_SECONDS: int = Field(
        default=60,
        ge=0,
        le=300,
        description="Seconds to wait for Valkey before aborting startup (0 = no wait)",
    )

    # ------------------------------------------------------------------
    # Spool
    # ------------------------------------------------------------------
    SPOOL_DIR: str = Field(
        description="Absolute directory holding render jobs (jobs/) and rendered PDFs (cache/).",
    )

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    RENDERER_POLL_INTERVAL_SECONDS: float = Field(
        default=1.0,
        ge=0.2,
        le=60.0,
        description="Seconds to wait between queue polls when the pending queue is empty.",
    )
    RENDERER_RENDER_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        ge=5.0,
        le=300.0,
        description="Maximum seconds one job may spend loading, rendering Markdown, and printing.",
    )
    RENDERER_MAX_PAGES: int = Field(
        default=100,
        ge=1,
        le=2000,
        description="Rendered PDFs with more pages than this are rejected instead of cached.",
    )
    RENDERER_ERROR_TTL_SECONDS: int = Field(
        default=600,
        ge=10,
        le=86400,
        description="Seconds a render failure note stays readable by the producer.",
    )
    RENDERER_CACHE_MAX_AGE_DAYS: int = Field(
        default=30,
        ge=0,
        le=3650,
        description=(
            "Days a cached PDF may go unrequested before the renderer deletes it; 0 keeps cached PDFs forever. "
            "Abandoned job directories are pruned either way."
        ),
    )
    RENDERER_CHROMIUM_SANDBOX: bool = Field(
        default=True,
        description=(
            "Run Chromium with its sandbox. Disable only on hosts where the sandbox cannot start; "
            "the renderer processes untrusted author content."
        ),
    )

    # ------------------------------------------------------------------
    # Presence and healthcheck
    # ------------------------------------------------------------------
    RENDERER_WORKER_ID: str = Field(
        default="",
        description="Stable worker ID; defaults to '<fqdn>:<pid>' when empty.",
    )
    RENDERER_PRESENCE_INTERVAL_SECONDS: float = Field(
        default=30.0,
        ge=1.0,
        le=300.0,
        description="Seconds between Valkey worker-presence heartbeats.",
    )
    RENDERER_PRESENCE_TTL_SECONDS: int = Field(
        default=60,
        ge=2,
        le=3600,
        description="TTL for the Valkey worker-presence live marker.",
    )
    RENDERER_HEARTBEAT_FILE: str = Field(
        default="/tmp/renderer-heartbeat",
        description="Absolute path touched periodically while the worker process is healthy.",
    )
    RENDERER_HEARTBEAT_INTERVAL_SECONDS: float = Field(
        default=10.0,
        ge=1.0,
        le=300.0,
        description="How often the worker refreshes its heartbeat file.",
    )
    RENDERER_HEARTBEAT_STALE_SECONDS: float = Field(
        default=30.0,
        ge=2.0,
        le=3600.0,
        description="Maximum heartbeat-file age before the container is considered unhealthy.",
    )

    @field_validator("LOG_LEVEL")
    @classmethod
    def validate_log_level(cls, v: str | None) -> str | None:
        """Validate NOCA_LOG_LEVEL against the standard logging levels."""
        if v is None:
            return None
        upper = v.upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if upper not in allowed:
            raise ValueError(f"NOCA_LOG_LEVEL must be one of {allowed}, got '{v}'")
        return upper

    @field_validator("SPOOL_DIR")
    @classmethod
    def validate_spool_dir(cls, v: str) -> str:
        """Require an absolute spool path so producers and the renderer agree on it."""
        v = v.strip()
        if not v or not Path(v).is_absolute():
            raise ValueError("NOCA_SPOOL_DIR must be an absolute path.")
        return v

    @field_validator("RENDERER_PRESENCE_TTL_SECONDS")
    @classmethod
    def validate_presence_ttl(cls, v: int, info) -> int:  # type: ignore[no-untyped-def]
        """Require the live-marker TTL to exceed the heartbeat interval."""
        interval = info.data.get("RENDERER_PRESENCE_INTERVAL_SECONDS")
        if interval is not None and v <= float(interval):
            raise ValueError("RENDERER_PRESENCE_TTL_SECONDS must be greater than RENDERER_PRESENCE_INTERVAL_SECONDS.")
        return v

    @field_validator("RENDERER_HEARTBEAT_FILE")
    @classmethod
    def validate_heartbeat_file(cls, v: str) -> str:
        """Require an absolute heartbeat path so the healthcheck resolves the same file."""
        if not v.startswith("/"):
            raise ValueError("NOCA_RENDERER_HEARTBEAT_FILE must be an absolute path.")
        return v

    @field_validator("RENDERER_HEARTBEAT_STALE_SECONDS")
    @classmethod
    def validate_heartbeat_stale(cls, v: float, info) -> float:  # type: ignore[no-untyped-def]
        """Require the staleness threshold to exceed the refresh interval."""
        interval = info.data.get("RENDERER_HEARTBEAT_INTERVAL_SECONDS")
        if interval is not None and v <= float(interval):
            raise ValueError(
                "NOCA_RENDERER_HEARTBEAT_STALE_SECONDS must be greater than NOCA_RENDERER_HEARTBEAT_INTERVAL_SECONDS."
            )
        return v

    @property
    def resolved_log_level(self) -> int:
        """Effective logging level: explicit NOCA_LOG_LEVEL, else env-based default."""
        if self.LOG_LEVEL is not None:
            return int(getattr(logging, self.LOG_LEVEL))
        return logging.INFO if self.ENVIRONMENT == Environment.PRODUCTION else logging.DEBUG

    @property
    def valkey_url(self) -> str:
        """Redis-protocol URL for Valkey connections."""
        auth = ""
        if self.VALKEY_USER and self.VALKEY_PASSWORD:
            auth = f"{self.VALKEY_USER}:{self.VALKEY_PASSWORD}@"
        elif self.VALKEY_PASSWORD:
            auth = f":{self.VALKEY_PASSWORD}@"
        return f"redis://{auth}{self.VALKEY_SERVER}:{self.VALKEY_PORT}/{self.VALKEY_DB}"


settings = Settings()  # type: ignore[call-arg]
