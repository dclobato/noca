#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Refresh cadence, coordination, fallback, and memory-only email checks."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from arena.services import disposable_email_service as policy
from arena.services.disposable_email_data import DomainSnapshot
from shared.services.network_utils import NetworkService, NetworkServiceError
from shared.services.valkey_service import ValkeyRuntime


class MemoryCache:
    """Deterministic shared cache with expiry for refresh behavior tests."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.now = 2_000_000_000.0
        self.reads: list[str] = []
        self.available = True

    async def get(self, key: str) -> str | None:
        """Read a live key or report a miss/outage."""
        self.reads.append(key)
        if self.expires.get(key, float("inf")) <= self.now:
            self.values.pop(key, None)
        return self.values.get(key) if self.available else None

    async def exists(self, key: str) -> bool | None:
        """Report blob presence without reading its payload."""
        return key in self.values if self.available else None

    async def set(self, key: str, value: str, *, ex: int) -> None:
        """Write a cooldown key if the shared cache is available."""
        if self.available:
            self.values[key] = value
            self.expires[key] = self.now + ex

    async def set_if_absent(self, key: str, value: str, *, ex: int) -> bool | None:
        """Acquire only a currently unclaimed live key."""
        if not self.available:
            return None
        if await self.get(key) is not None:
            return False
        await self.set(key, value, ex=ex)
        return True

    async def set_many(self, values: dict[str, str]) -> bool:
        """Publish both values in one indivisible operation."""
        if not self.available:
            return False
        self.values.update(values)
        return True


def cached_snapshot(cache: MemoryCache, *, count: int = 2_000, age: int = 0) -> None:
    """Publish a realistic-sized list whose timestamp can be made stale."""
    domains = [f"burner{index}.com" for index in range(count)]
    cache.values[policy.SNAPSHOT_KEY] = json.dumps(
        {"domains": domains, "version": "original", "updated_at": cache.now - age}
    )
    cache.values[policy.VERSION_KEY] = "original"


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> MemoryCache:
    """Give every service in a test the same controllable wall clock."""
    shared = MemoryCache()
    monkeypatch.setattr(policy.time, "time", lambda: shared.now)
    return shared


def checker(cache: MemoryCache, content: bytes = b"", *, status: int = 200) -> policy.DisposableEmailService:
    """Build a service using in-memory HTTP and Valkey stand-ins."""
    network = MagicMock(spec=NetworkService)
    if status == 200:
        network.make_text_request.return_value = content.decode("utf-8")
    else:
        network.make_text_request.side_effect = NetworkServiceError(f"HTTP {status}")
    return policy.DisposableEmailService(cast(ValkeyRuntime, cache), network_service=network)


def domain_body(count: int = 2_000) -> bytes:
    """Return a normal list above the sanity threshold."""
    return "\n".join(f"burner{index}.com" for index in range(count)).encode()


@pytest.mark.parametrize(
    ("email", "expected"),
    [
        ("User@MAILINATOR.com", True),
        ("u@a.b.mailinator.com", True),
        ("u@notmailinator.com", False),
        ("u@gmail.com", False),
        ("u@bücher.de", True),
        ("not-an-email", "invalid"),
    ],
)
def test_checker_matches_label_boundaries_and_validator_idna(cache: MemoryCache, email: str, expected: object) -> None:
    """Matching must use the validator's ASCII domain and complete labels."""
    service = checker(cache)
    service._snapshot = DomainSnapshot(frozenset({"mailinator.com", "xn--bcher-kva.de"}), "v", cache.now)
    if expected == "invalid":
        with pytest.raises(ValueError):
            service.check(email)
    else:
        assert service.check(email) is expected
    assert cache.reads == []


def test_allowlist_is_exact_and_precedes_the_blocklist(cache: MemoryCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """A confirmed false positive can be exempted without exempting descendants."""
    monkeypatch.setattr(policy, "ALLOWED_DOMAINS", frozenset({"permanent.com"}))
    service = checker(cache)
    service._snapshot = DomainSnapshot(frozenset({"permanent.com"}), "v", cache.now)
    assert service.check("u@permanent.com") is False
    assert service.check("u@sub.permanent.com") is True


def test_missing_list_is_reported_once_and_fails_open(cache: MemoryCache, caplog: pytest.LogCaptureFixture) -> None:
    """An outage must neither block signup nor log once per incoming request."""
    service = checker(cache)
    assert service.check("u@mailinator.com") is None
    assert service.check("u@mailinator.com") is None
    assert caplog.text.count("signup checks fail open") == 1


@pytest.mark.asyncio
async def test_refresh_is_due_on_first_start_and_at_72_hours(cache: MemoryCache) -> None:
    """Refresh from successful publication time, independent of traffic."""
    service = checker(cache, domain_body())
    await service.refresh()
    version = cache.values[policy.VERSION_KEY]
    assert service.check("u@burner0.com") is True
    assert policy.RETRY_KEY not in cache.values
    cache.reads.clear()
    cache.now += policy.REFRESH_SECONDS - 1
    await service.refresh()
    assert cache.values[policy.VERSION_KEY] == version
    assert policy.SNAPSHOT_KEY not in cache.reads
    cache.now += 1
    await service.refresh()
    assert cache.values[policy.VERSION_KEY] != version


@pytest.mark.asyncio
async def test_replica_adopts_changed_version_without_downloading(cache: MemoryCache) -> None:
    """A second replica uses the published blob and never contacts upstream."""
    publisher = checker(cache, domain_body())
    await publisher.refresh()
    replica = checker(cache, status=503)
    await replica.refresh()
    assert replica.check("u@burner0.com") is True
    assert policy.RETRY_KEY not in cache.values


@pytest.mark.asyncio
async def test_concurrent_refreshes_download_once(cache: MemoryCache) -> None:
    """The SET NX EX lease suppresses parallel downloads without publication fencing."""
    entered = threading.Event()
    finish = threading.Event()
    requests = 0

    def blocked(*args: object, **kwargs: object) -> str:
        nonlocal requests
        requests += 1
        entered.set()
        assert finish.wait(timeout=5)
        return domain_body().decode()

    network = MagicMock(spec=NetworkService)
    network.make_text_request.side_effect = blocked
    first = policy.DisposableEmailService(cast(ValkeyRuntime, cache), network_service=network)
    pending = asyncio.create_task(first.refresh())
    assert await asyncio.to_thread(entered.wait, 5)
    await checker(cache, domain_body()).refresh()
    finish.set()
    await pending
    assert requests == 1


@pytest.mark.parametrize("delete_version", [True, False])
@pytest.mark.asyncio
async def test_lost_snapshot_is_immediately_due(cache: MemoryCache, delete_version: bool) -> None:
    """A retained local list must not postpone rebuilding lost Valkey data."""
    cached_snapshot(cache)
    service = checker(cache, domain_body())
    await service.refresh()
    del cache.values[policy.SNAPSHOT_KEY]
    if delete_version:
        del cache.values[policy.VERSION_KEY]
    await service.refresh()
    assert policy.SNAPSHOT_KEY in cache.values
    assert cache.values[policy.VERSION_KEY] != "original"


@pytest.mark.parametrize("count", [10, 999, 1_000])
@pytest.mark.asyncio
async def test_sanity_guards_preserve_previous_list(cache: MemoryCache, count: int) -> None:
    """Reject tiny lists and a drop exceeding half the previous domain count."""
    cached_snapshot(cache, count=3_000, age=policy.REFRESH_SECONDS)
    service = checker(cache, domain_body(count))
    await service.refresh()
    assert cache.values[policy.VERSION_KEY] == "original"
    assert service.check("u@burner2999.com") is True
    assert cache.values[policy.RETRY_KEY] == "1"


@pytest.mark.asyncio
async def test_exactly_half_is_accepted(cache: MemoryCache) -> None:
    """The shrink guard refuses below 50%, rather than refusing the boundary."""
    cached_snapshot(cache, count=2_000, age=policy.REFRESH_SECONDS)
    await checker(cache, domain_body(1_000)).refresh()
    assert cache.values[policy.VERSION_KEY] != "original"


@pytest.mark.asyncio
async def test_failure_retries_after_one_hour(cache: MemoryCache) -> None:
    """Keep stale data and coordinate retry cooldown across replicas."""
    cached_snapshot(cache, age=policy.REFRESH_SECONDS)
    failing = checker(cache, status=503)
    await failing.refresh()
    healthy = checker(cache, domain_body())
    cache.now += policy.RETRY_SECONDS - 1
    await healthy.refresh()
    assert cache.values[policy.VERSION_KEY] == "original"
    cache.now += 1
    await healthy.refresh()
    assert cache.values[policy.VERSION_KEY] != "original"


@pytest.mark.asyncio
async def test_valkey_outage_keeps_local_data_without_downloading(cache: MemoryCache) -> None:
    """A replica serves its last valid list while its coordination store is down."""
    cached_snapshot(cache)
    service = checker(cache, status=503)
    await service.refresh()
    cache.available = False
    await service.refresh()
    assert service.check("u@burner0.com") is True
    assert policy.RETRY_KEY not in cache.values


@pytest.mark.asyncio
async def test_lifespan_loads_cache_then_runs_and_cancels_refresh(
    cache: MemoryCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup does not wait for HTTP, and shutdown cancels in-flight work."""
    cached_snapshot(cache)
    service = checker(cache)
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_refresh() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(service, "refresh", blocked_refresh)
    await service.start()
    assert service.check("u@burner0.com") is True
    await asyncio.wait_for(entered.wait(), timeout=1)
    await service.stop()
    assert cancelled.is_set()
    assert service._task is None


@pytest.mark.asyncio
async def test_upstream_fetch_delegates_to_shared_txt_service(cache: MemoryCache) -> None:
    """Arena owns the list policy, while shared owns the HTTP download."""
    service = checker(cache, domain_body())
    await service.refresh()
    service._network_service.make_text_request.assert_called_once_with(
        policy.DOMAINS_URL, timeout=30, max_response_size=10 * 1024 * 1024
    )
    assert policy.DOMAINS_URL.endswith("/domains.txt")


@pytest.mark.asyncio
async def test_failed_publication_retains_local_list_and_sets_retry(cache: MemoryCache) -> None:
    """A downloaded list must not be reported as published on storage failure."""
    cached_snapshot(cache, age=policy.REFRESH_SECONDS)
    service = checker(cache, domain_body())
    cache.set_many = AsyncMock(return_value=False)
    await service.refresh()
    assert cache.values[policy.VERSION_KEY] == "original"
    assert cache.values[policy.RETRY_KEY] == "1"
    assert service.check("u@burner0.com") is True


@pytest.mark.asyncio
async def test_bulk_processing_runs_outside_the_event_loop(cache: MemoryCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """Loading, normalizing, and serializing a full list must leave the loop free."""
    loop_thread = threading.get_ident()
    work_threads: dict[str, int] = {}
    original_decode = DomainSnapshot.from_json
    original_parse = policy.parse_domains
    original_encode = DomainSnapshot.to_json

    def decode(payload: str) -> DomainSnapshot:
        work_threads["cached_snapshot"] = threading.get_ident()
        return original_decode(payload)

    def parse(content: bytes) -> frozenset[str]:
        work_threads["downloaded_domains"] = threading.get_ident()
        return original_parse(content)

    def encode(snapshot: DomainSnapshot) -> str:
        work_threads["publication"] = threading.get_ident()
        return original_encode(snapshot)

    monkeypatch.setattr(DomainSnapshot, "from_json", staticmethod(decode))
    monkeypatch.setattr(policy, "parse_domains", parse)
    monkeypatch.setattr(DomainSnapshot, "to_json", encode)
    cached_snapshot(cache, age=policy.REFRESH_SECONDS)
    service = checker(cache, domain_body())
    await service.refresh()
    assert set(work_threads) == {"cached_snapshot", "downloaded_domains", "publication"}
    assert all(thread != loop_thread for thread in work_threads.values())
    assert cache.values[policy.VERSION_KEY] != "original"
    assert service.check("u@burner0.com") is True
