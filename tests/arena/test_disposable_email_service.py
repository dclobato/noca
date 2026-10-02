#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Valkey-set checks, on-demand background refresh, coordination, and fallback."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Collection, Sequence
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from arena.services import disposable_email_service as policy
from shared.services.network_utils import NetworkService, NetworkServiceError
from shared.services.valkey_service import ValkeyRuntime
from shared.services.valkey_service.key_values import SetMembership


class MemoryValkey:
    """Deterministic shared store with expiry mirroring the runtime methods used."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sets: dict[str, frozenset[str]] = {}
        self.expires: dict[str, float] = {}
        self.now = 2_000_000_000.0
        self.available = True
        self.membership_reads = 0

    async def get(self, key: str) -> str | None:
        """Read a live key or report a miss/outage."""
        if self.expires.get(key, float("inf")) <= self.now:
            self.values.pop(key, None)
        return self.values.get(key) if self.available else None

    async def set(self, key: str, value: str, *, ex: int) -> None:
        """Write a cooldown key if the store is available."""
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

    async def read_set_membership(self, set_key: str, stamp_key: str, values: Sequence[str]) -> SetMembership | None:
        """Answer stamp, presence, and membership together, like the pipeline."""
        if not self.available:
            return None
        self.membership_reads += 1
        members = self.sets.get(set_key, frozenset())
        return SetMembership(
            stamp=self.values.get(stamp_key),
            set_present=set_key in self.sets,
            members=[value in members for value in values],
        )

    async def set_cardinality(self, set_key: str) -> int | None:
        """Return the set size, 0 when absent."""
        return len(self.sets.get(set_key, frozenset())) if self.available else None

    async def replace_set(
        self,
        set_key: str,
        members: Collection[str],
        *,
        staging_key: str,
        stamp_key: str,
        stamp: str,
        staging_ttl_seconds: int,
    ) -> bool:
        """Swap set and stamp in one step."""
        if not self.available:
            return False
        assert staging_key.startswith(policy.STAGING_KEY_PREFIX)
        self.sets[set_key] = frozenset(members)
        self.values[stamp_key] = stamp
        return True


def publish(store: MemoryValkey, *, count: int = 2_000, age: int = 0) -> None:
    """Publish a realistic-sized list whose timestamp can be made stale."""
    store.sets[policy.DOMAINS_KEY] = frozenset(f"burner{index}.com" for index in range(count))
    store.values[policy.FETCHED_AT_KEY] = repr(store.now - age)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryValkey:
    """Give every service in a test the same controllable wall clock."""
    shared = MemoryValkey()
    monkeypatch.setattr(policy.time, "time", lambda: shared.now)
    return shared


def checker(store: MemoryValkey, content: bytes = b"", *, status: int = 200) -> policy.DisposableEmailService:
    """Build a service using in-memory HTTP and Valkey stand-ins."""
    network = MagicMock(spec=NetworkService)
    if status == 200:
        network.make_text_request.return_value = content.decode("utf-8")
    else:
        network.make_text_request.side_effect = NetworkServiceError(f"HTTP {status}")
    return policy.DisposableEmailService(cast(ValkeyRuntime, store), network_service=network)


def domain_body(count: int = 2_000) -> bytes:
    """Return a normal list above the sanity threshold."""
    return "\n".join(f"burner{index}.com" for index in range(count)).encode()


async def drain(service: policy.DisposableEmailService) -> None:
    """Wait for any background refresh the check scheduled."""
    if service._refresh_task is not None:
        await service._refresh_task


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
@pytest.mark.asyncio
async def test_checker_matches_label_boundaries_and_validator_idna(
    store: MemoryValkey, email: str, expected: object
) -> None:
    """Matching must use the validator's ASCII domain and complete labels."""
    store.sets[policy.DOMAINS_KEY] = frozenset({"mailinator.com", "xn--bcher-kva.de", "com"})
    store.values[policy.FETCHED_AT_KEY] = repr(store.now)
    service = checker(store)
    if expected == "invalid":
        with pytest.raises(ValueError):
            await service.check(email)
    else:
        assert await service.check(email) is expected
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_check_is_one_round_trip(store: MemoryValkey) -> None:
    """Domain and every ancestor are probed together, not one read each."""
    publish(store)
    assert await checker(store).check("u@a.b.c.burner1.com") is True
    assert store.membership_reads == 1


@pytest.mark.asyncio
async def test_allowlist_is_exact_and_precedes_the_blocklist(
    store: MemoryValkey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed false positive can be exempted without exempting descendants."""
    monkeypatch.setattr(policy, "ALLOWED_DOMAINS", frozenset({"burner1.com"}))
    publish(store)
    service = checker(store)
    assert await service.check("u@burner1.com") is False
    assert await service.check("u@sub.burner1.com") is True


@pytest.mark.asyncio
async def test_valkey_outage_fails_open_and_logs_once(store: MemoryValkey, caplog: pytest.LogCaptureFixture) -> None:
    """An outage must neither block signup, log per request, nor start downloads."""
    publish(store)
    store.available = False
    service = checker(store, domain_body())
    assert await service.check("u@burner0.com") is None
    assert await service.check("u@burner0.com") is None
    assert caplog.text.count("signup checks fail open") == 1
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_missing_list_fails_open_and_refreshes_in_background(store: MemoryValkey) -> None:
    """The first signup is not delayed by the download it triggers."""
    service = checker(store, domain_body())
    assert await service.check("u@burner0.com") is None
    assert policy.DOMAINS_KEY not in store.sets
    await drain(service)
    assert await service.check("u@burner0.com") is True
    assert policy.RETRY_KEY not in store.values


@pytest.mark.asyncio
async def test_stale_list_keeps_answering_while_refreshing(store: MemoryValkey) -> None:
    """Expiry is logical: the old list still answers once 72 hours have passed."""
    publish(store, count=2_000, age=policy.REFRESH_SECONDS)
    service = checker(store, domain_body(3_000))
    assert await service.check("u@burner0.com") is True
    assert await service.check("u@burner2999.com") is False
    await drain(service)
    assert await service.check("u@burner2999.com") is True
    assert float(store.values[policy.FETCHED_AT_KEY]) == store.now


@pytest.mark.asyncio
async def test_fresh_list_does_not_refresh(store: MemoryValkey) -> None:
    """Below 72 hours the check never schedules a download."""
    publish(store, age=policy.REFRESH_SECONDS - 1)
    service = checker(store, domain_body())
    assert await service.check("u@burner0.com") is True
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_one_background_refresh_per_process(store: MemoryValkey) -> None:
    """Concurrent signups on a stale list share the in-flight refresh task."""
    publish(store, age=policy.REFRESH_SECONDS)
    service = checker(store, domain_body())
    await service.check("u@burner0.com")
    task = service._refresh_task
    await service.check("u@burner1.com")
    assert service._refresh_task is task
    await drain(service)


@pytest.mark.asyncio
async def test_concurrent_refreshes_download_once(store: MemoryValkey) -> None:
    """The SET NX EX lease suppresses parallel downloads across replicas."""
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
    first = policy.DisposableEmailService(cast(ValkeyRuntime, store), network_service=network)
    pending = asyncio.create_task(first.refresh())
    assert await asyncio.to_thread(entered.wait, 5)
    await checker(store, domain_body()).refresh()
    finish.set()
    await pending
    assert requests == 1


@pytest.mark.asyncio
async def test_lost_set_is_immediately_due(store: MemoryValkey) -> None:
    """A surviving stamp must not postpone rebuilding a lost set."""
    publish(store)
    del store.sets[policy.DOMAINS_KEY]
    service = checker(store, domain_body())
    assert await service.check("u@burner0.com") is None
    await drain(service)
    assert await service.check("u@burner0.com") is True


@pytest.mark.parametrize("count", [10, 999, 1_000])
@pytest.mark.asyncio
async def test_sanity_guards_preserve_previous_list(store: MemoryValkey, count: int) -> None:
    """Reject tiny lists and a drop exceeding half the previous domain count."""
    publish(store, count=3_000, age=policy.REFRESH_SECONDS)
    stamp = store.values[policy.FETCHED_AT_KEY]
    service = checker(store, domain_body(count))
    await service.refresh()
    assert store.values[policy.FETCHED_AT_KEY] == stamp
    assert await service.check("u@burner2999.com") is True
    assert store.values[policy.RETRY_KEY] == "1"


@pytest.mark.asyncio
async def test_exactly_half_is_accepted(store: MemoryValkey) -> None:
    """The shrink guard refuses below 50%, rather than refusing the boundary."""
    publish(store, count=2_000, age=policy.REFRESH_SECONDS)
    await checker(store, domain_body(1_000)).refresh()
    assert len(store.sets[policy.DOMAINS_KEY]) == 1_000


@pytest.mark.asyncio
async def test_failure_retries_after_one_hour(store: MemoryValkey) -> None:
    """Keep stale data and coordinate retry cooldown across replicas."""
    publish(store, age=policy.REFRESH_SECONDS)
    stamp = store.values[policy.FETCHED_AT_KEY]
    await checker(store, status=503).refresh()
    healthy = checker(store, domain_body())
    store.now += policy.RETRY_SECONDS - 1
    await healthy.refresh()
    assert store.values[policy.FETCHED_AT_KEY] == stamp
    store.now += 1
    await healthy.refresh()
    assert store.values[policy.FETCHED_AT_KEY] != stamp


@pytest.mark.asyncio
async def test_failed_publication_retains_list_and_sets_retry(store: MemoryValkey) -> None:
    """A downloaded list must not be reported as published on storage failure."""
    publish(store, age=policy.REFRESH_SECONDS)
    stamp = store.values[policy.FETCHED_AT_KEY]
    store.replace_set = AsyncMock(return_value=False)  # type: ignore[method-assign]
    service = checker(store, domain_body())
    await service.refresh()
    assert store.values[policy.FETCHED_AT_KEY] == stamp
    assert store.values[policy.RETRY_KEY] == "1"
    assert await service.check("u@burner0.com") is True


@pytest.mark.parametrize("stamp", ["garbage", "nan", "-1"])
@pytest.mark.asyncio
async def test_malformed_stamp_is_treated_as_missing(store: MemoryValkey, stamp: str) -> None:
    """A corrupt stamp fails open and triggers republication."""
    publish(store)
    store.values[policy.FETCHED_AT_KEY] = stamp
    service = checker(store, domain_body())
    assert await service.check("u@burner0.com") is None
    await drain(service)
    assert await service.check("u@burner0.com") is True


@pytest.mark.asyncio
async def test_start_schedules_refresh_and_stop_cancels_it(
    store: MemoryValkey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup does not wait for HTTP, and shutdown cancels in-flight work."""
    service = checker(store)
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
    await asyncio.wait_for(entered.wait(), timeout=1)
    await service.stop()
    assert cancelled.is_set()
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_background_errors_are_logged_not_raised(
    store: MemoryValkey, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Unexpected storage errors must not escape the detached task."""
    service = checker(store)
    monkeypatch.setattr(store, "set_cardinality", AsyncMock(side_effect=RuntimeError("boom")))
    await service.start()
    await drain(service)
    assert "refresh cycle failed" in caplog.text


@pytest.mark.asyncio
async def test_upstream_fetch_delegates_to_shared_txt_service(store: MemoryValkey) -> None:
    """Arena owns the list policy, while shared owns the HTTP download."""
    service = checker(store, domain_body())
    await service.refresh()
    service._network_service.make_text_request.assert_called_once_with(  # type: ignore[attr-defined]
        policy.DOMAINS_URL, timeout=30, max_response_size=10 * 1024 * 1024
    )
    assert policy.DOMAINS_URL.endswith("/domains.txt")


@pytest.mark.asyncio
async def test_parsing_runs_outside_the_event_loop(store: MemoryValkey, monkeypatch: pytest.MonkeyPatch) -> None:
    """Normalizing a full list must leave the loop free."""
    loop_thread = threading.get_ident()
    work_threads: list[int] = []
    original_parse = policy.parse_domains

    def parse(content: bytes) -> frozenset[str]:
        work_threads.append(threading.get_ident())
        return original_parse(content)

    monkeypatch.setattr(policy, "parse_domains", parse)
    await checker(store, domain_body()).refresh()
    assert work_threads and work_threads[0] != loop_thread
    assert len(store.sets[policy.DOMAINS_KEY]) == 2_000
