"""Unit tests for AsyncTTLCache with stampede protection (TASK-3.1)."""

import asyncio
import logging
import time
from typing import Any

import pytest

from app.core.cache import AsyncTTLCache


class FakeClock:
    """Deterministic monotonic clock for TTL testing."""

    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_set_and_get_respects_ttl_and_allow_stale() -> None:
    """Verify basic set/get, expiration via monotonic clock, and allow_stale."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=10.0, clock=clock)

    cache.set("sessions", ["s1", "s2"])
    assert cache.get("sessions") == ["s1", "s2"]

    clock.advance(9.9)
    assert cache.get("sessions") == ["s1", "s2"]

    clock.advance(0.2)
    assert cache.get("sessions") is None
    assert cache.get("sessions", allow_stale=True) == ["s1", "s2"]


async def test_unexpired_cache_hit_returns_under_1ms() -> None:
    """Unexpired cache hits must return in < 1ms."""
    cache = AsyncTTLCache(default_ttl=60.0)
    cache.set("flights", {"count": 1500})

    async def never_called() -> dict[str, int]:
        raise AssertionError("Fetcher should not be called on cache hit")

    # Warm up once
    warm = await cache.get_or_fetch("flights", never_called)
    assert warm.status == "hit"

    iterations = 200
    start = time.perf_counter()
    for _ in range(iterations):
        result = await cache.get_or_fetch("flights", never_called)
        assert result.status == "hit"
        assert result.value == {"count": 1500}
    elapsed = time.perf_counter() - start

    avg_ms = (elapsed / iterations) * 1000.0
    assert avg_ms < 1.0


async def test_concurrent_misses_invoke_fetcher_once() -> None:
    """50 concurrent callers on a cold key must invoke fetcher exactly once."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=30.0, clock=clock)
    call_count = 0

    async def slow_fetcher() -> dict[str, str]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        return {"payload": "fresh"}

    results = await asyncio.gather(
        *(cache.get_or_fetch("roster", slow_fetcher) for _ in range(50))
    )

    assert call_count == 1
    assert all(r.value == {"payload": "fresh"} for r in results)
    statuses = [r.status for r in results]
    assert statuses.count("miss") == 1
    assert statuses.count("hit") == 49

    stats = cache.stats()
    assert stats.misses == 1
    assert stats.hits == 49
    assert stats.hit_ratio == pytest.approx(49 / 50)
    assert stats.active_keys == 1


async def test_per_key_locks_do_not_block_other_keys() -> None:
    """A slow fetch on key_a must not block concurrent fetch on key_b."""
    cache = AsyncTTLCache(default_ttl=30.0)
    gate = asyncio.Event()

    async def fetch_a() -> str:
        await gate.wait()
        return "value_a"

    async def fetch_b() -> str:
        return "value_b"

    task_a = asyncio.create_task(cache.get_or_fetch("key_a", fetch_a))
    await asyncio.sleep(0)  # Let task_a acquire key_a lock and wait on gate

    # key_b must complete immediately without waiting for key_a
    res_b = await asyncio.wait_for(cache.get_or_fetch("key_b", fetch_b), timeout=0.5)
    assert res_b.value == "value_b"
    assert res_b.status == "miss"

    gate.set()
    res_a = await task_a
    assert res_a.value == "value_a"


async def test_expired_key_refreshes_once_under_concurrent_load() -> None:
    """Concurrent callers on an expired key trigger exactly one refresh."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=10.0, clock=clock)
    version = 0

    async def fetcher() -> int:
        nonlocal version
        await asyncio.sleep(0.01)
        version += 1
        return version

    first = await cache.get_or_fetch("schedules", fetcher)
    assert first.value == 1
    assert first.status == "miss"

    clock.advance(15.0)

    refreshed = await asyncio.gather(
        *(cache.get_or_fetch("schedules", fetcher) for _ in range(10))
    )
    assert version == 2
    assert all(r.value == 2 for r in refreshed)
    assert [r.status for r in refreshed].count("miss") == 1
    assert [r.status for r in refreshed].count("hit") == 9


async def test_stale_fallback_on_fetcher_error() -> None:
    """Transient fetcher errors return stale value when allowed, or raise otherwise."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=10.0, clock=clock)
    cache.set("positions", [{"id": "ac1"}])

    clock.advance(12.0)

    async def failing_fetcher() -> list[dict[str, str]]:
        raise RuntimeError("Upstream 504 Gateway Timeout")

    stale_res = await cache.get_or_fetch(
        "positions",
        failing_fetcher,
        allow_stale_on_error=True,
    )
    assert stale_res.status == "stale"
    assert stale_res.value == [{"id": "ac1"}]
    assert stale_res.age_seconds == pytest.approx(12.0)
    assert stale_res.ttl_remaining == 0.0
    assert cache.stats().stale_hits == 1

    with pytest.raises(RuntimeError, match="504"):
        await cache.get_or_fetch(
            "positions",
            failing_fetcher,
            allow_stale_on_error=False,
        )

    with pytest.raises(RuntimeError, match="504"):
        await cache.get_or_fetch(
            "never_cached_key",
            failing_fetcher,
            allow_stale_on_error=True,
        )


async def test_force_refresh_bypasses_unexpired_entry() -> None:
    """force_refresh=True invokes fetcher even if entry is unexpired."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=60.0, clock=clock)
    cache.set("sessions", ["old"])

    async def fetcher() -> list[str]:
        return ["new"]

    res = await cache.get_or_fetch("sessions", fetcher, force_refresh=True)
    assert res.status == "miss"
    assert res.value == ["new"]
    assert cache.get("sessions") == ["new"]


async def test_invalidation_prune_and_stats() -> None:
    """Verify invalidate, invalidate_prefix, prune_expired, clear, and stats."""
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=10.0, clock=clock)
    assert cache.stats().hit_ratio == 0.0

    cache.set("route:1", [1, 2], ttl=5.0)
    cache.set("route:2", [3, 4], ttl=20.0)
    cache.set("sessions", ["s1"], ttl=20.0)

    assert cache.stats().active_keys == 3
    assert cache.stats().total_keys == 3

    clock.advance(6.0)
    assert cache.stats().active_keys == 2
    assert cache.stats().total_keys == 3

    pruned = cache.prune_expired()
    assert pruned == 1
    assert cache.stats().total_keys == 2

    removed_prefix = cache.invalidate_prefix("route:")
    assert removed_prefix == 1
    assert cache.get("route:2") is None
    assert cache.get("sessions") == ["s1"]

    assert cache.invalidate("sessions") is True
    assert cache.invalidate("sessions") is False

    cache.set("a", 1)
    cache.set("b", 2)
    cleared = cache.clear()
    assert cleared == 2
    assert cache.stats().total_keys == 0
    assert cache.stats().active_keys == 0


async def test_invalid_ttl_raises_value_error() -> None:
    """Negative default_ttl or key ttl raises ValueError."""
    with pytest.raises(ValueError, match="default_ttl"):
        AsyncTTLCache(default_ttl=-1.0)

    cache = AsyncTTLCache(default_ttl=10.0)
    with pytest.raises(ValueError, match="ttl"):
        cache.set("k", "v", ttl=-0.5)

    async def ok() -> Any:
        return "v"

    with pytest.raises(ValueError, match="ttl"):
        await cache.get_or_fetch("k", ok, ttl=-5.0)


async def test_concurrent_misses_coalesce_stale_fallback_and_log_error(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers on a failed refresh invoke fetcher once and share stale fallback."""
    monkeypatch.setattr(logging.getLogger("oryxgate"), "propagate", True)
    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=10.0, clock=clock)
    cache.set("positions", [{"id": "ac1"}])
    clock.advance(15.0)

    call_count = 0

    async def failing_fetcher() -> list[dict[str, str]]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("Upstream 504 Gateway Timeout")

    with caplog.at_level("WARNING", logger="oryxgate.core.cache"):
        results = await asyncio.gather(
            *(cache.get_or_fetch("positions", failing_fetcher, allow_stale_on_error=True) for _ in range(15))
        )

    assert call_count == 1
    assert all(r.status == "stale" for r in results)
    assert all(r.value == [{"id": "ac1"}] for r in results)
    assert "positions" in caplog.text
    assert "Upstream 504" in caplog.text


async def test_concurrent_misses_coalesce_exception_when_no_stale() -> None:
    """Concurrent callers on a cold-key error invoke fetcher once and all receive the error."""
    cache = AsyncTTLCache(default_ttl=10.0)
    call_count = 0

    async def failing_fetcher() -> str:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("Upstream down")

    outcomes = await asyncio.gather(
        *(
            cache.get_or_fetch("cold_key", failing_fetcher, allow_stale_on_error=True)
            for _ in range(10)
        ),
        return_exceptions=True,
    )

    assert call_count == 1
    assert all(isinstance(o, RuntimeError) and "Upstream down" in str(o) for o in outcomes)

    # Subsequent call after the failed single-flight retries normally
    async def recovered_fetcher() -> str:
        return "recovered"

    res = await cache.get_or_fetch("cold_key", recovered_fetcher)
    assert res.value == "recovered"
    assert res.status == "miss"


async def test_leader_cancellation_wakes_coalesced_waiters() -> None:
    """Cancelling the leader task mid-fetch wakes queued waiters instead of hanging."""
    cache = AsyncTTLCache(default_ttl=10.0)
    started = asyncio.Event()
    never_finishes = asyncio.Event()

    async def slow_fetcher() -> str:
        started.set()
        await never_finishes.wait()
        return "unreachable"

    leader = asyncio.create_task(cache.get_or_fetch("cancel_key", slow_fetcher))
    await started.wait()

    waiters = [
        asyncio.create_task(cache.get_or_fetch("cancel_key", slow_fetcher))
        for _ in range(5)
    ]
    await asyncio.sleep(0)  # Let waiters attach to the in-flight future

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    outcomes = await asyncio.wait_for(
        asyncio.gather(*waiters, return_exceptions=True),
        timeout=0.5,
    )
    assert all(isinstance(o, asyncio.CancelledError) for o in outcomes)

    # Subsequent call starts a fresh single-flight cleanly
    async def fresh_fetcher() -> str:
        return "fresh"

    res = await cache.get_or_fetch("cancel_key", fresh_fetcher)
    assert res.value == "fresh"
    assert res.status == "miss"
