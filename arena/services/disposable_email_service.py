#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Disposable-domain checks against a Valkey set refreshed on demand in the background."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid

from arena.services.disposable_email_data import (
    DOMAINS_URL,
    DOWNLOAD_TIMEOUT_SECONDS,
    MAX_DOWNLOAD_BYTES,
    parse_domains,
)
from shared.services.email_validation import EmailValidationService
from shared.services.network_utils import NetworkService
from shared.services.valkey_service import ValkeyRuntime

logger = logging.getLogger(__name__)

DOMAINS_KEY = "arena:disposable-email:domains"
FETCHED_AT_KEY = "arena:disposable-email:fetched-at"
STAGING_KEY_PREFIX = "arena:disposable-email:staging:"
LOCK_KEY = "arena:disposable-email:refresh-lock"
RETRY_KEY = "arena:disposable-email:retry"
REFRESH_SECONDS = 72 * 60 * 60
RETRY_SECONDS = 60 * 60
LOCK_SECONDS = 120
STAGING_TTL_SECONDS = 5 * 60

MIN_DOMAIN_COUNT = 1_000

# Exact-domain exceptions for confirmed false positives. The normal list
# currently requires no exceptions for the audited mainstream/privacy providers.
ALLOWED_DOMAINS: frozenset[str] = frozenset()


def _parse_fetched_at(stamp: str | None) -> float | None:
    """Return a usable publication timestamp, treating malformed values as absent."""
    if stamp is None:
        return None
    try:
        value = float(stamp)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


class DisposableEmailService:
    """Check domains against the shared Valkey set and refresh it when stale.

    The set is never expired by TTL: a stale list keeps answering until a
    validated replacement is published, so a failed download never removes it.
    """

    def __init__(
        self,
        valkey_runtime: ValkeyRuntime,
        *,
        network_service: NetworkService | None = None,
    ) -> None:
        """Initialize with the application's existing Valkey runtime.

        Args:
            valkey_runtime: Shared runtime holding the set and coordination keys.
            network_service: Shared text downloader; defaults to NetworkService.
        """
        self._runtime = valkey_runtime
        self._network_service = network_service or NetworkService(logger=logger)
        self._refresh_task: asyncio.Task[None] | None = None
        self._warned_unavailable = False

    async def check(self, email: str) -> bool | None:
        """Classify a syntactically validated email with one Valkey round trip.

        A missing or stale list schedules a background refresh; this call never
        waits for the download.

        Args:
            email: An address already validated by EmailValidationService.

        Returns:
            True for a listed domain or descendant, False otherwise, or None
            when Valkey or the list is unavailable. Callers allow signup on None.
        """
        domain = EmailValidationService.ascii_domain(email)
        if domain in ALLOWED_DOMAINS:
            return False
        labels = domain.split(".")
        candidates = [".".join(labels[index:]) for index in range(len(labels) - 1)]
        if not candidates:
            return False
        state = await self._runtime.read_set_membership(DOMAINS_KEY, FETCHED_AT_KEY, candidates)
        if state is None:
            self._warn_unavailable("Valkey unavailable")
            return None
        fetched_at = _parse_fetched_at(state.stamp)
        if fetched_at is None or not state.set_present:
            self._schedule_refresh()
            self._warn_unavailable("list not published yet")
            return None
        if time.time() - fetched_at >= REFRESH_SECONDS:
            self._schedule_refresh()
        self._warned_unavailable = False
        return any(state.members)

    def _warn_unavailable(self, reason: str) -> None:
        """Log one warning per outage rather than one per signup."""
        if not self._warned_unavailable:
            logger.warning("Disposable email list unavailable (%s); signup checks fail open", reason)
            self._warned_unavailable = True

    def _schedule_refresh(self) -> None:
        """Start at most one background refresh per process."""
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_logged(), name="disposable-email-refresh")

    async def _refresh_logged(self) -> None:
        """Run a refresh whose unexpected errors must not escape a detached task."""
        try:
            await self.refresh()
        except Exception:
            logger.exception("Disposable email refresh cycle failed")

    async def start(self) -> None:
        """Schedule one startup refresh check so the first signup finds a list."""
        self._schedule_refresh()

    async def stop(self) -> None:
        """Cancel refresh work before the application's Valkey runtime closes."""
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
            self._refresh_task = None

    async def _published_count_if_due(self) -> int | None:
        """Return the current set size when a refresh is due, else None.

        Returns:
            The published domain count (0 when absent) if the list is missing
            or older than REFRESH_SECONDS; None when fresh or Valkey is down.
        """
        count = await self._runtime.set_cardinality(DOMAINS_KEY)
        if count is None:
            return None
        fetched_at = _parse_fetched_at(await self._runtime.get(FETCHED_AT_KEY))
        if count > 0 and fetched_at is not None and time.time() - fetched_at < REFRESH_SECONDS:
            return None
        return count

    async def refresh(self) -> None:
        """Download and publish a new list when due, coordinated across replicas."""
        if await self._published_count_if_due() is None or await self._runtime.get(RETRY_KEY) is not None:
            return
        # Let the short lock expire naturally. Duplicate valid publications are
        # harmless; owner fencing and release scripts are unnecessary here.
        if not await self._runtime.set_if_absent(LOCK_KEY, "1", ex=LOCK_SECONDS):
            return
        # Another replica may have published between our check and acquisition.
        previous_count = await self._published_count_if_due()
        if previous_count is None:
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
            if len(domains) * 2 < previous_count:
                raise ValueError("Disposable domain list lost more than half its domains")
            published = await self._runtime.replace_set(
                DOMAINS_KEY,
                domains,
                staging_key=f"{STAGING_KEY_PREFIX}{uuid.uuid4().hex}",
                stamp_key=FETCHED_AT_KEY,
                stamp=repr(time.time()),
                staging_ttl_seconds=STAGING_TTL_SECONDS,
            )
            if not published:
                raise RuntimeError("Disposable domain list could not be published")
            logger.info("Updated disposable email list: domains=%d", len(domains))
        except Exception:  # A background task must keep the last valid list and never raise.
            logger.exception("Disposable email refresh failed; retaining the last valid list")
            await self._runtime.set(RETRY_KEY, "1", ex=RETRY_SECONDS)
