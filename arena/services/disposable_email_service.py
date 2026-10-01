#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Memory-only email checks with a replica-coordinated background list refresh."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

from arena.services.disposable_email_data import (
    DOMAINS_URL,
    DOWNLOAD_TIMEOUT_SECONDS,
    MAX_DOWNLOAD_BYTES,
    DomainSnapshot,
    parse_domains,
)
from shared.services.email_validation import EmailValidationService
from shared.services.network_utils import NetworkService
from shared.services.valkey_service import ValkeyRuntime

logger = logging.getLogger(__name__)

SNAPSHOT_KEY = "arena:disposable-email:snapshot"
VERSION_KEY = "arena:disposable-email:version"
LOCK_KEY = "arena:disposable-email:refresh-lock"
RETRY_KEY = "arena:disposable-email:retry"
REFRESH_SECONDS = 72 * 60 * 60
POLL_SECONDS = 5 * 60
RETRY_SECONDS = 60 * 60
LOCK_SECONDS = 120

MIN_DOMAIN_COUNT = 1_000

# Exact-domain exceptions for confirmed false positives. The normal list
# currently requires no exceptions for the audited mainstream/privacy providers.
ALLOWED_DOMAINS: frozenset[str] = frozenset()


class DisposableEmailService:
    """Own the local domain snapshot and its lifespan-managed refresh task."""

    def __init__(
        self,
        valkey_runtime: ValkeyRuntime,
        *,
        network_service: NetworkService | None = None,
    ) -> None:
        """Initialize with the application's existing Valkey runtime.

        Args:
            valkey_runtime: Shared runtime for snapshots and coordination.
            network_service: Shared text downloader; defaults to NetworkService.
        """
        self._runtime = valkey_runtime
        self._network_service = network_service or NetworkService(logger=logger)
        self._snapshot: DomainSnapshot | None = None
        self._shared_snapshot_present = False
        self._task: asyncio.Task[None] | None = None
        self._warned_unavailable = False

    def check(self, email: str) -> bool | None:
        """Classify a syntactically validated email without network or database IO.

        Args:
            email: An address already validated by EmailValidationService.

        Returns:
            True for a listed domain or descendant, False otherwise, or None
            when no snapshot is available. Callers allow signup on None.
        """
        domain = EmailValidationService.ascii_domain(email)
        if domain in ALLOWED_DOMAINS:
            return False
        if self._snapshot is None:
            if not self._warned_unavailable:
                logger.warning("Disposable email list unavailable; signup checks fail open")
                self._warned_unavailable = True
            return None
        labels = domain.split(".")
        return any(".".join(labels[index:]) in self._snapshot.domains for index in range(len(labels) - 1))

    async def start(self) -> None:
        """Load the cached snapshot and start refreshing without awaiting HTTP."""
        await self._sync_snapshot()
        self._task = asyncio.create_task(self._run(), name="disposable-email-refresh")

    async def stop(self) -> None:
        """Cancel refresh work before the application's Valkey runtime closes."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _sync_snapshot(self) -> None:
        """Read small metadata first and load the blob only when it changes.

        A presence lookup detects a lost blob even if its version key survived.
        Missing shared data never discards an already loaded local snapshot.
        """
        self._shared_snapshot_present = False
        version = await self._runtime.get(VERSION_KEY)
        if version is not None and self._snapshot is not None and version == self._snapshot.version:
            self._shared_snapshot_present = await self._runtime.exists(SNAPSHOT_KEY) is True
            return
        payload = await self._runtime.get(SNAPSHOT_KEY)
        if payload is None:
            return
        try:
            snapshot = await asyncio.to_thread(DomainSnapshot.from_json, payload)
        except ValueError, TypeError, UnicodeError:
            logger.warning("Invalid cached disposable email list; keeping the local snapshot")
            return
        self._shared_snapshot_present = True
        if self._snapshot is not None and self._snapshot.version == snapshot.version:
            return
        self._snapshot = snapshot
        self._warned_unavailable = False
        logger.info(
            "Loaded disposable email list: domains=%d age_seconds=%.0f",
            len(snapshot.domains),
            max(0, time.time() - snapshot.updated_at),
        )

    def _refresh_due(self) -> bool:
        """Treat a missing shared snapshot as immediately due, even with local data."""
        return (
            not self._shared_snapshot_present
            or self._snapshot is None
            or time.time() - self._snapshot.updated_at >= REFRESH_SECONDS
        )

    async def refresh(self) -> None:
        """Synchronize replicas and download only when the shared list is due."""
        await self._sync_snapshot()
        if not self._refresh_due() or await self._runtime.get(RETRY_KEY) is not None:
            return
        # Let the short lock expire naturally. Duplicate valid publications are
        # harmless; owner fencing and release scripts are unnecessary here.
        if not await self._runtime.set_if_absent(LOCK_KEY, "1", ex=LOCK_SECONDS):
            return
        # Another replica may have published between our check and acquisition.
        await self._sync_snapshot()
        if not self._refresh_due():
            return
        try:
            async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
                text = await asyncio.to_thread(
                    self._network_service.make_text_request,
                    DOMAINS_URL,
                    timeout=DOWNLOAD_TIMEOUT_SECONDS,
                    max_response_size=MAX_DOWNLOAD_BYTES,
                )
            domains = await asyncio.to_thread(parse_domains, text.encode("utf-8"))
            if len(domains) < MIN_DOMAIN_COUNT:
                raise ValueError("Disposable domain list is below the minimum domain count")
            if self._snapshot is not None and len(domains) * 2 < len(self._snapshot.domains):
                raise ValueError("Disposable domain list lost more than half its domains")
            snapshot = DomainSnapshot(domains=domains, version=uuid.uuid4().hex, updated_at=time.time())
            payload = await asyncio.to_thread(snapshot.to_json)
            if not await self._runtime.set_many({SNAPSHOT_KEY: payload, VERSION_KEY: snapshot.version}):
                raise RuntimeError("Disposable domain list could not be published")
            self._snapshot = snapshot
            self._shared_snapshot_present = True
            self._warned_unavailable = False
            logger.info("Updated disposable email list: domains=%d age_seconds=0", len(domains))
        except Exception:  # The loop must keep serving the last known valid list.
            logger.exception("Disposable email refresh failed; retaining the last valid list")
            await self._runtime.set(RETRY_KEY, "1", ex=RETRY_SECONDS)

    async def _run(self) -> None:
        """Poll independently of signup traffic until lifespan shutdown."""
        while True:
            try:
                await self.refresh()
            except Exception:
                logger.exception("Disposable email refresh cycle failed")
            await asyncio.sleep(POLL_SECONDS)
