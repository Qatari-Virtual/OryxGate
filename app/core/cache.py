"""Async In-Memory TTL Cache with per-key single-flight stampede protection (TASK-3.1)."""

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

logger = logging.getLogger("oryxgate.core.cache")

T = TypeVar("T")

CacheStatus = Literal["hit", "miss", "stale"]


@dataclass(slots=True, frozen=True)
class CacheEntry(Generic[T]):
    """Internal cache entry storing value and monotonic expiration bounds."""

    value: T
    created_at: float
    expires_at: float
    ttl: float


@dataclass(slots=True, frozen=True)
class CacheLookupResult(Generic[T]):
    """Result envelope returned by AsyncTTLCache.get_or_fetch."""

    value: T
    status: CacheStatus
    age_seconds: float
    ttl_remaining: float


@dataclass(slots=True, frozen=True)
class CacheStats:
    """Thread-safe snapshot of cache hit/miss metrics and key counts."""

    hits: int
    misses: int
    stale_hits: int
    hit_ratio: float
    active_keys: int
    total_keys: int


class AsyncTTLCache:
    """Async in-memory TTL cache with per-key single-flight coalescing."""

    def __init__(
        self,
        default_ttl: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if default_ttl < 0:
            raise ValueError("default_ttl must be non-negative")
        self._default_ttl = default_ttl
        self._clock = clock
        self._entries: dict[str, CacheEntry[Any]] = {}
        self._inflight: dict[str, asyncio.Future[CacheLookupResult[Any]]] = {}
        self._stats_lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._stale_hits = 0

    def _resolve_ttl(self, ttl: float | None) -> float:
        resolved = self._default_ttl if ttl is None else ttl
        if resolved < 0:
            raise ValueError("ttl must be non-negative")
        return resolved

    def _record_hit(self) -> None:
        with self._stats_lock:
            self._hits += 1

    def _record_miss(self) -> None:
        with self._stats_lock:
            self._misses += 1

    def _record_stale_hit(self) -> None:
        with self._stats_lock:
            self._stale_hits += 1

    def _get_fresh_entry(self, key: str, now: float) -> CacheEntry[Any] | None:
        entry = self._entries.get(key)
        if entry is not None and now < entry.expires_at:
            return entry
        return None

    def get(self, key: str, *, allow_stale: bool = False) -> Any | None:
        """Retrieve a cached value if unexpired, or optionally return a stale value."""
        now = self._clock()
        entry = self._entries.get(key)
        if entry is None:
            self._record_miss()
            return None

        if now < entry.expires_at:
            self._record_hit()
            return entry.value

        if allow_stale:
            self._record_stale_hit()
            return entry.value

        self._record_miss()
        return None

    def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        """Store or overwrite a cache entry with the specified or default TTL."""
        resolved_ttl = self._resolve_ttl(ttl)
        now = self._clock()
        self._entries[key] = CacheEntry(
            value=value,
            created_at=now,
            expires_at=now + resolved_ttl,
            ttl=resolved_ttl,
        )

    async def get_or_fetch(
        self,
        key: str,
        fetcher: Callable[[], Awaitable[T]],
        *,
        ttl: float | None = None,
        force_refresh: bool = False,
        allow_stale_on_error: bool = True,
    ) -> CacheLookupResult[T]:
        """Return unexpired cached value or coalesce concurrent misses onto one fetch."""
        resolved_ttl = self._resolve_ttl(ttl)

        if not force_refresh:
            now = self._clock()
            entry = self._get_fresh_entry(key, now)
            if entry is not None:
                self._record_hit()
                return CacheLookupResult(
                    value=entry.value,
                    status="hit",
                    age_seconds=max(0.0, now - entry.created_at),
                    ttl_remaining=max(0.0, entry.expires_at - now),
                )

        inflight = self._inflight.get(key)
        if inflight is not None:
            leader_result = await asyncio.shield(inflight)
            if leader_result.status == "stale":
                if not allow_stale_on_error:
                    raise RuntimeError(
                        f"Upstream fetch failed for key {key!r} and stale fallback is disabled"
                    )
                self._record_stale_hit()
                return leader_result

            now = self._clock()
            self._record_hit()
            fresh_entry = self._entries.get(key)
            if fresh_entry is not None:
                return CacheLookupResult(
                    value=fresh_entry.value,
                    status="hit",
                    age_seconds=max(0.0, now - fresh_entry.created_at),
                    ttl_remaining=max(0.0, fresh_entry.expires_at - now),
                )
            return CacheLookupResult(
                value=leader_result.value,
                status="hit",
                age_seconds=leader_result.age_seconds,
                ttl_remaining=leader_result.ttl_remaining,
            )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[CacheLookupResult[T]] = loop.create_future()
        self._inflight[key] = future
        self._record_miss()
        stale_entry = self._entries.get(key)

        try:
            try:
                value = await fetcher()
            except Exception as exc:
                logger.warning(
                    "Cache fetcher failed for key=%r: %s",
                    key,
                    exc,
                )
                if allow_stale_on_error and stale_entry is not None:
                    now = self._clock()
                    self._record_stale_hit()
                    stale_result = CacheLookupResult(
                        value=stale_entry.value,
                        status="stale",
                        age_seconds=max(0.0, now - stale_entry.created_at),
                        ttl_remaining=0.0,
                    )
                    if not future.done():
                        future.set_result(stale_result)
                    return stale_result

                if not future.done():
                    future.set_exception(exc)
                    future.exception()
                raise

            now = self._clock()
            self._entries[key] = CacheEntry(
                value=value,
                created_at=now,
                expires_at=now + resolved_ttl,
                ttl=resolved_ttl,
            )
            result = CacheLookupResult(
                value=value,
                status="miss",
                age_seconds=0.0,
                ttl_remaining=resolved_ttl,
            )
            if not future.done():
                future.set_result(result)
            return result
        finally:
            if not future.done():
                future.cancel()
            self._inflight.pop(key, None)

    def peek_entry(self, key: str) -> CacheEntry[Any] | None:
        """Return the raw CacheEntry for key without updating hit/miss counters."""
        return self._entries.get(key)

    def invalidate(self, key: str) -> bool:
        """Remove a single key from the cache. Returns True if it existed."""
        return self._entries.pop(key, None) is not None

    def invalidate_prefix(self, prefix: str) -> int:
        """Remove all keys starting with prefix. Returns number of keys removed."""
        matching_keys = [k for k in self._entries if k.startswith(prefix)]
        for key in matching_keys:
            self._entries.pop(key, None)
        return len(matching_keys)

    def prune_expired(self, prefix: str = "") -> int:
        """Remove expired entries whose key starts with prefix. Returns count removed."""
        now = self._clock()
        expired_keys = [
            key
            for key, entry in self._entries.items()
            if key.startswith(prefix) and now >= entry.expires_at
        ]
        for key in expired_keys:
            self._entries.pop(key, None)
        return len(expired_keys)

    def clear(self) -> int:
        """Clear all cached entries. Returns number of entries removed."""
        count = len(self._entries)
        self._entries.clear()
        return count

    def stats(self) -> CacheStats:
        """Return a thread-safe snapshot of cache performance and key counts."""
        now = self._clock()
        with self._stats_lock:
            hits = self._hits
            misses = self._misses
            stale_hits = self._stale_hits

        total_lookups = hits + misses
        hit_ratio = (hits / total_lookups) if total_lookups > 0 else 0.0
        entries_snapshot = list(self._entries.values())
        active_keys = sum(1 for entry in entries_snapshot if now < entry.expires_at)

        return CacheStats(
            hits=hits,
            misses=misses,
            stale_hits=stale_hits,
            hit_ratio=hit_ratio,
            active_keys=active_keys,
            total_keys=len(entries_snapshot),
        )
