#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Similarity worker settings.

Reads the same ``NOCA_``-prefixed ``.env`` file as the other NOCA modules. The
worker-specific knobs live under ``NOCA_SIMILARITY_*``. The database connection
is the common ``NOCA_DB_*`` set rather than an Arena-only one, because the same
worker will also read the Web schema.
"""

from __future__ import annotations

import logging

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.connection_urls import build_database_url, build_valkey_url
from shared.enumerations import Environment


class Settings(BaseSettings):
    """Similarity worker runtime configuration."""

    model_config = SettingsConfigDict(
        env_prefix="NOCA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ------------------------------------------------------------------
    # Database (the Arena schema; Web joins it later)
    # ------------------------------------------------------------------
    DB_USER: str
    DB_PASSWORD: str
    DB_SERVER: str
    DB_PORT: int = Field(default=5432, gt=0, le=65535, description="PostgreSQL port (1-65535)")
    DB_NAME: str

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
    # Valkey (presence and pause signalling only; never work discovery)
    # ------------------------------------------------------------------
    VALKEY_SERVER: str | None = Field(default="127.0.0.1", description="Valkey/Redis host")
    VALKEY_PORT: int = Field(default=6379, gt=0, le=65535, description="Valkey port (1-65535)")
    VALKEY_DB: int = Field(default=0, ge=0, description="Valkey logical database index")
    VALKEY_USER: str | None = Field(default=None, description="Valkey ACL username")
    VALKEY_PASSWORD: str | None = Field(default=None, description="Valkey password")
    VALKEY_HEALTHCHECK_INTERVAL_SECONDS: int = Field(
        default=5, ge=1, le=300, description="Valkey ping/reconnect interval in seconds"
    )
    STARTUP_TIMEOUT_SECONDS: int = Field(
        default=60,
        ge=0,
        le=300,
        description="Seconds to wait for PostgreSQL and Valkey before aborting startup (0 = no wait)",
    )

    # ------------------------------------------------------------------
    # Worker pause/resume control
    # ------------------------------------------------------------------
    WORKER_COMMAND_SECRET: str = Field(
        default="",
        validation_alias="NOCA_WORKER_COMMAND_SECRET",
        description=(
            "Shared HMAC secret for verifying pause/resume commands. When empty, signed nudges are "
            "ignored; the durable pause state in PostgreSQL is still read."
        ),
    )
    SIMILARITY_WORKER_COMMAND_POLL_SECONDS: float = Field(
        default=3.0, ge=0.5, le=60.0, description="Seconds between Valkey pause/resume command-key polls."
    )
    SIMILARITY_WORKER_COMMAND_FRESHNESS_SECONDS: float = Field(
        default=30.0, ge=1.0, le=300.0, description="Symmetric freshness window (seconds) for a signed command."
    )
    SIMILARITY_WORKER_COMMAND_NONCE_TTL_SECONDS: int = Field(
        default=60, ge=2, le=3600, description="TTL of the single-use command nonce; must exceed the freshness window."
    )
    SIMILARITY_PAUSE_RECONCILE_SECONDS: float = Field(
        default=60.0,
        ge=5.0,
        le=3600.0,
        description="Seconds between re-reads of the durable pause state in PostgreSQL.",
    )
    SIMILARITY_WORKER_ID: str = Field(
        default="", description="Stable worker ID; defaults to '<fqdn>:<pid>' when empty."
    )
    SIMILARITY_PRESENCE_INTERVAL_SECONDS: float = Field(
        default=30.0, ge=1.0, le=300.0, description="Seconds between Valkey worker-presence heartbeats."
    )
    SIMILARITY_PRESENCE_TTL_SECONDS: int = Field(
        default=60, ge=2, le=3600, description="TTL for the Valkey worker-presence live marker."
    )
    SIMILARITY_HEARTBEAT_FILE: str = Field(
        default="/tmp/similarity-heartbeat",
        description="Absolute path touched periodically while the worker process is healthy.",
    )
    SIMILARITY_HEARTBEAT_INTERVAL_SECONDS: float = Field(
        default=10.0, ge=1.0, le=300.0, description="How often the worker refreshes its heartbeat file."
    )
    SIMILARITY_HEARTBEAT_STALE_SECONDS: float = Field(
        default=30.0,
        ge=2.0,
        le=3600.0,
        description="Maximum heartbeat-file age before the container is considered unhealthy.",
    )

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------
    SIMILARITY_POLL_INTERVAL_SECONDS: float = Field(
        default=60.0,
        ge=5.0,
        le=3600.0,
        description=(
            "Seconds to wait when no analysis is due. Also the wait after an infrastructure error and "
            "the first hold of a grouper whose publication was stale."
        ),
    )
    SIMILARITY_DOLOS_EXECUTABLE: str = Field(
        default="dolos", description="Name or path of the Dolos executable inside the container."
    )
    SIMILARITY_ANALYSIS_TIMEOUT_SECONDS: float = Field(
        default=300.0,
        ge=5.0,
        le=3600.0,
        description=(
            "Wall-clock limit of one Dolos run (one problem and language of one list). "
            "An operational guard, not a service level."
        ),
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

    @field_validator("SIMILARITY_DOLOS_EXECUTABLE")
    @classmethod
    def validate_executable(cls, v: str) -> str:
        """Require a non-empty executable name or path."""
        stripped = v.strip()
        if not stripped:
            raise ValueError("NOCA_SIMILARITY_DOLOS_EXECUTABLE cannot be empty.")
        return stripped

    @field_validator("SIMILARITY_HEARTBEAT_FILE")
    @classmethod
    def validate_heartbeat_file(cls, v: str) -> str:
        """Require an absolute heartbeat path so the healthcheck resolves the same file."""
        if not v.startswith("/"):
            raise ValueError("NOCA_SIMILARITY_HEARTBEAT_FILE must be an absolute path.")
        return v

    @model_validator(mode="after")
    def validate_relations(self) -> Settings:
        """Require each TTL or staleness window to outlast the interval it guards."""
        if self.SIMILARITY_PRESENCE_TTL_SECONDS <= self.SIMILARITY_PRESENCE_INTERVAL_SECONDS:
            raise ValueError(
                "NOCA_SIMILARITY_PRESENCE_TTL_SECONDS must be greater than NOCA_SIMILARITY_PRESENCE_INTERVAL_SECONDS."
            )
        if self.SIMILARITY_WORKER_COMMAND_NONCE_TTL_SECONDS <= self.SIMILARITY_WORKER_COMMAND_FRESHNESS_SECONDS:
            raise ValueError(
                "NOCA_SIMILARITY_WORKER_COMMAND_NONCE_TTL_SECONDS must exceed "
                "NOCA_SIMILARITY_WORKER_COMMAND_FRESHNESS_SECONDS."
            )
        if self.SIMILARITY_HEARTBEAT_STALE_SECONDS <= self.SIMILARITY_HEARTBEAT_INTERVAL_SECONDS:
            raise ValueError(
                "NOCA_SIMILARITY_HEARTBEAT_STALE_SECONDS must be greater than "
                "NOCA_SIMILARITY_HEARTBEAT_INTERVAL_SECONDS."
            )
        return self

    @property
    def resolved_log_level(self) -> int:
        """Effective logging level: explicit NOCA_LOG_LEVEL, else env-based default."""
        if self.LOG_LEVEL is not None:
            return int(getattr(logging, self.LOG_LEVEL))
        return logging.INFO if self.ENVIRONMENT == Environment.PRODUCTION else logging.DEBUG

    @property
    def db_url(self) -> str:
        """Async-compatible PostgreSQL URL for SQLAlchemy, with credentials percent-encoded.

        A password containing ``@``, ``:``, ``/`` or ``#`` would otherwise change
        which part of the URL is the host. The container entrypoint encodes the
        same values, so both agree on what the credentials are.
        """
        return build_database_url(self.DB_USER, self.DB_PASSWORD, self.DB_SERVER, self.DB_PORT, self.DB_NAME)

    @property
    def valkey_url(self) -> str:
        """Redis-protocol URL for Valkey connections, with credentials percent-encoded."""
        return build_valkey_url(
            self.VALKEY_SERVER, self.VALKEY_PORT, self.VALKEY_DB, self.VALKEY_USER, self.VALKEY_PASSWORD
        )


settings = Settings()  # type: ignore[call-arg]
