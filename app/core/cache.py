"""Async In-Memory TTL Cache with per-key stampede protection (TASK-3.1)."""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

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
    """Async in-memory TTL cache with per-key locking to prevent thundering herds."""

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
        self._locks: dict[str, asyncio.Lock] = {}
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
        """Return unexpired cached value or fetch once under a per-key asyncio.Lock."""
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

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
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

            self._record_miss()
            stale_entry = self._entries.get(key)

            try:
                value = await fetcher()
            except Exception:
                if allow_stale_on_error and stale_entry is not None:
                    now = self._clock()
                    self._record_stale_hit()
                    return CacheLookupResult(
                        value=stale_entry.value,
                        status="stale",
                        age_seconds=max(0.0, now - stale_entry.created_at),
                        ttl_remaining=0.0,
                    )
                raise

            now = self._clock()
            self._entries[key] = CacheEntry(
                value=value,
                created_at=now,
                expires_at=now + resolved_ttl,
                ttl=resolved_ttl,
            )
            return CacheLookupResult(
                value=value,
                status="miss",
                age_seconds=0.0,
                ttl_remaining=resolved_ttl,
            )

    def _cleanup_lock_if_idle(self, key: str) -> None:
        lock = self._locks.get(key)
        if lock is not None and not lock.locked():
            self._locks.pop(key, None)

    def invalidate(self, key: str) -> bool:
        """Remove a single key from the cache. Returns True if it existed."""
        existed = self._entries.pop(key, None) is not None
        self._cleanup_lock_if_idle(key)
        return existed

    def invalidate_prefix(self, prefix: str) -> int:
        """Remove all keys starting with prefix. Returns number of keys removed."""
        matching_keys = [k for k in self._entries if k.startswith(prefix)]
        for key in matching_keys:
            self._entries.pop(key, None)
            self._cleanup_lock_if_idle(key)
        return len(matching_keys)

    def prune_expired(self) -> int:
        """Remove all expired entries from the cache. Returns count removed."""
        now = self._clock()
        expired_keys = [
            key for key, entry in self._entries.items() if now >= entry.expires_at
        ]
        for key in expired_keys:
            self._entries.pop(key, None)
            self._cleanup_lock_if_idle(key)
        return len(expired_keys)

    def clear(self) -> int:
        """Clear all cached entries. Returns number of entries removed."""
        count = len(self._entries)
        self._entries.clear()
        for key in list(self._locks):
            self._cleanup_lock_if_idle(key)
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
