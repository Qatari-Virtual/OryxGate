"""Expired flight log pages leave memory; other cached data stays for stale fallback."""

from app.core.cache import AsyncTTLCache
from app.services.aircraft_flights import FLIGHT_LOG_CACHE_PREFIX


def test_prune_by_prefix_drops_only_expired_flight_log_pages() -> None:
    now = [0.0]
    cache = AsyncTTLCache(clock=lambda: now[0])
    cache.set(f"{FLIGHT_LOG_CACHE_PREFIX}a:p1:s100", {}, ttl=300)
    cache.set("upstream:v3:roster", [], ttl=300)

    now[0] = 301.0

    assert cache.prune_expired(FLIGHT_LOG_CACHE_PREFIX) == 1
    assert cache.peek_entry("upstream:v3:roster") is not None
