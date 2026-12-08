"""Cache inspection and admin invalidation REST endpoints (TASK-5.5)."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.v1.fleet import LIVE_SNAPSHOT_CACHE_KEY, get_app_cache
from app.core.cache import AsyncTTLCache
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token, require_admin
from app.models.fleet import LiveFleetSnapshot
from app.models.health import ResponseMeta

router = APIRouter(prefix="/cache", tags=["Cache"])


class ApiCallCounts(BaseModel):
    """Upstream API call counters tracked across gateway endpoints."""

    v3_aircraft: int = Field(default=0, ge=0, description="IF v3 organization aircraft calls")
    v3_schedules: int = Field(default=0, ge=0, description="IF v3 organization schedule calls")
    v3_positions: int = Field(default=0, ge=0, description="IF v3 aircraft position calls")
    v2_sessions: int = Field(default=0, ge=0, description="IF v2 sessions calls")
    v2_flights: int = Field(default=0, ge=0, description="IF v2 session flights calls")
    v2_routes: int = Field(default=0, ge=0, description="IF v2 flight route calls")


class CacheStatsData(BaseModel):
    """Payload data for GET /api/v1/cache/stats."""

    refetch_count: int = Field(..., ge=0, description="Total cache misses triggering refetches")
    cache_hits: int = Field(..., ge=0, description="Total fresh cache hits")
    cache_misses: int = Field(..., ge=0, description="Total cache misses")
    stale_hits: int = Field(..., ge=0, description="Total stale-while-error fallback hits")
    hit_ratio: float = Field(..., ge=0.0, le=1.0, description="Ratio of hits to total lookups")
    active_keys: int = Field(..., ge=0, description="Currently unexpired cache entries")
    total_keys: int = Field(..., ge=0, description="Total stored cache entries (including expired)")
    last_refetch_time: datetime | None = Field(
        default=None, description="UTC timestamp of the latest cached live fleet snapshot"
    )
    cached_aircraft_count: int = Field(
        default=0, ge=0, description="Total aircraft in the cached live fleet snapshot"
    )
    cached_active_flights_count: int = Field(
        default=0, ge=0, description="Active flights in the cached live fleet snapshot"
    )
    api_call_counts: ApiCallCounts = Field(
        default_factory=ApiCallCounts,
        description="Upstream Infinite Flight API call counts",
    )


class CacheStatsResponse(BaseModel):
    """Standard response envelope for GET /api/v1/cache/stats."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: CacheStatsData = Field(..., description="Cache metrics and upstream call counts")
    meta: ResponseMeta = Field(..., description="Response metadata")


class CacheInvalidateData(BaseModel):
    """Payload data for POST /api/v1/cache/invalidate."""

    message: str = Field(..., description="Human-readable invalidation confirmation")
    evicted_keys: int = Field(..., ge=0, description="Number of cache entries evicted")


class CacheInvalidateResponse(BaseModel):
    """Standard response envelope for POST /api/v1/cache/invalidate."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: CacheInvalidateData = Field(..., description="Invalidation summary")
    meta: ResponseMeta = Field(..., description="Response metadata")


def _get_api_call_counts(request: Request) -> ApiCallCounts:
    raw_counts = getattr(request.app.state, "api_call_counts", None)
    if isinstance(raw_counts, dict):
        return ApiCallCounts(
            v3_aircraft=int(raw_counts.get("v3_aircraft", 0)),
            v3_schedules=int(raw_counts.get("v3_schedules", 0)),
            v3_positions=int(raw_counts.get("v3_positions", 0)),
            v2_sessions=int(raw_counts.get("v2_sessions", 0)),
            v2_flights=int(raw_counts.get("v2_flights", 0)),
            v2_routes=int(raw_counts.get("v2_routes", 0)),
        )
    return ApiCallCounts()


@router.get(
    "/stats",
    response_model=CacheStatsResponse,
    summary="Cache Metrics & Upstream Call Counts",
    description="Return in-memory cache hit/miss ratios, key counts, and upstream API call counters.",
)
async def get_cache_stats(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
) -> CacheStatsResponse:
    """Return current in-memory cache metrics and cached fleet snapshot summary."""
    stats = cache.stats()
    snapshot_entry = cache.peek_entry(LIVE_SNAPSHOT_CACHE_KEY)

    last_refetch_time: datetime | None = None
    cached_aircraft_count = 0
    cached_active_flights_count = 0
    if snapshot_entry is not None and isinstance(snapshot_entry.value, LiveFleetSnapshot):
        snapshot = snapshot_entry.value
        last_refetch_time = snapshot.generated_at
        cached_aircraft_count = snapshot.total_aircraft
        cached_active_flights_count = snapshot.active_flights_count

    return CacheStatsResponse(
        success=True,
        data=CacheStatsData(
            refetch_count=stats.misses,
            cache_hits=stats.hits,
            cache_misses=stats.misses,
            stale_hits=stats.stale_hits,
            hit_ratio=round(stats.hit_ratio, 6),
            active_keys=stats.active_keys,
            total_keys=stats.total_keys,
            last_refetch_time=last_refetch_time,
            cached_aircraft_count=cached_aircraft_count,
            cached_active_flights_count=cached_active_flights_count,
            api_call_counts=_get_api_call_counts(request),
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.post(
    "/invalidate",
    response_model=CacheInvalidateResponse,
    summary="Invalidate In-Memory Cache",
    description="Evict all in-memory cache entries (requires admin scope). Next read re-polls upstream.",
)
async def invalidate_cache(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_admin)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
) -> CacheInvalidateResponse:
    """Evict all cached entries so subsequent queries re-poll upstream."""
    evicted = cache.clear()
    return CacheInvalidateResponse(
        success=True,
        data=CacheInvalidateData(
            message="Cache invalidated successfully.",
            evicted_keys=evicted,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )
