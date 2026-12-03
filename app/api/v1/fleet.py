"""Live fleet REST endpoints and snapshot caching guardrails (TASK-5.1 - TASK-5.3)."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache, CacheLookupResult
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token
from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    PilotMetadata,
    ScheduleMetadata,
)
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel
from app.services.fleet_fusion import LiveFleetService
from app.services.token_manager import TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

LIVE_SNAPSHOT_CACHE_KEY = "fleet:live:snapshot"
FORCE_REFRESH_DEBOUNCE_SECONDS = 15.0
MIN_LIVE_FLIGHTS_TTL_SECONDS = 20.0

FleetFetcher = Callable[[], Awaitable[LiveFleetSnapshot]]

router = APIRouter(prefix="/fleet", tags=["Fleet"])


class LiveFleetResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/live."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: LiveFleetSnapshot = Field(..., description="Consolidated live fleet snapshot")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


class StoppedAircraftItem(BaseModel):
    """Stopped/holding aircraft item returned by GET /api/v1/fleet/stopped."""

    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    registration: str = Field(..., description="Airframe registration")
    stopped_since: datetime | None = Field(
        default=None, description="UTC timestamp when the aircraft stopped"
    )
    stopped_duration_seconds: float | None = Field(
        default=None, description="Elapsed stopped duration in seconds"
    )
    stopped_display_time: str | None = Field(
        default=None, description="Human-readable stopped duration (e.g. '1.2h ago')"
    )
    stopped_at_tod: bool = Field(
        default=False, description="Whether stopped aircraft is holding at Top of Descent"
    )
    telemetry: AircraftTelemetry | None = Field(
        default=None, description="Last-known aircraft telemetry"
    )
    last_pilot: PilotMetadata | None = Field(
        default=None, description="Last-known pilot metadata"
    )
    active_schedule: ScheduleMetadata | None = Field(
        default=None, description="Active organization schedule metadata"
    )


class StoppedFleetData(BaseModel):
    """Payload data for GET /api/v1/fleet/stopped."""

    count: int = Field(..., ge=0, description="Number of stopped aircraft")
    stopped_aircraft: list[StoppedAircraftItem] = Field(
        default_factory=list, description="Stopped aircraft requiring pilot intervention"
    )


class StoppedFleetResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/stopped."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: StoppedFleetData = Field(..., description="Stopped aircraft payload")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


class AircraftDetailResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/aircraft/{registration_or_id}."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: LiveAircraftState = Field(..., description="Consolidated state for a single aircraft")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


def get_fleet_clock() -> Callable[[], float]:
    """Return monotonic clock callable for cache TTL and debounce timing."""
    return time.monotonic


def get_app_cache(
    request: Request,
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
) -> AsyncTTLCache:
    """Return the shared AsyncTTLCache bound to app.state."""
    cache = getattr(request.app.state, "cache", None)
    if not isinstance(cache, AsyncTTLCache):
        cache = AsyncTTLCache(default_ttl=MIN_LIVE_FLIGHTS_TTL_SECONDS, clock=clock)
        request.app.state.cache = cache
    return cache


def _get_force_refresh_lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "fleet_force_refresh_lock", None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        request.app.state.fleet_force_refresh_lock = lock
    return lock


def get_fleet_fetcher(
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
) -> FleetFetcher:
    """Build the default upstream live fleet fetcher using IFLiveClient and LiveFleetService."""

    async def _fetch_live_fleet() -> LiveFleetSnapshot:
        db = DatabaseManager(settings)
        await db.connect()
        try:
            tokens_model = IFLiveTokensModel(db)
            token_manager = TokenManager(
                tokens_model,
                client_id=settings.if_client_id,
                auth_base_url=settings.if_auth_base_url,
            )
            async with IFLiveClient(
                token_manager,
                organization_id=settings.if_organization_id,
            ) as if_client:
                roster_res = await cache.get_or_fetch(
                    "upstream:v3:roster",
                    if_client.list_organization_aircraft,
                    ttl=max(300.0, float(settings.cache_ttl_roster)),
                )
                schedules_res = await cache.get_or_fetch(
                    "upstream:v3:schedules",
                    if_client.list_organization_schedules,
                    ttl=max(60.0, float(settings.cache_ttl_schedules)),
                )
                sessions_res = await cache.get_or_fetch(
                    "upstream:v2:sessions",
                    if_client.get_sessions,
                    ttl=max(600.0, float(settings.cache_ttl_sessions)),
                )

                aircraft_list: list[dict[str, Any]] = roster_res.value
                schedules_list: list[dict[str, Any]] = schedules_res.value
                sessions_list: list[dict[str, Any]] = sessions_res.value

                schedules_by_aircraft: dict[str, list[dict[str, Any]]] = {}
                for sched in schedules_list:
                    ac_id = str(sched.get("aircraftId") or sched.get("aircraft_id") or "")
                    if ac_id:
                        schedules_by_aircraft.setdefault(ac_id, []).append(sched)

                candidate_flights: list[dict[str, Any]] = []
                for session in sessions_list:
                    session_id = str(session.get("id") or session.get("sessionId") or "")
                    if not session_id:
                        continue

                    async def _fetch_session_flights(
                        sid: str = session_id,
                    ) -> list[dict[str, Any]]:
                        return await if_client.get_flights(sid)

                    flights_res = await cache.get_or_fetch(
                        f"upstream:v2:flights:{session_id}",
                        _fetch_session_flights,
                        ttl=max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights)),
                    )
                    candidate_flights.extend(flights_res.value)

                async def _cached_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
                    async def _fetch_route() -> list[dict[str, Any]]:
                        return await if_client.get_flight_route(session_id, flight_id)

                    route_res = await cache.get_or_fetch(
                        f"upstream:v2:route:{session_id}:{flight_id}",
                        _fetch_route,
                        ttl=max(60.0, float(settings.cache_ttl_route)),
                    )
                    return list(route_res.value)

                service = LiveFleetService()
                return await service.fuse_fleet(
                    aircraft_list=aircraft_list,
                    candidate_flights=candidate_flights,
                    schedules_by_aircraft=schedules_by_aircraft,
                    get_flight_route=_cached_route,
                )
        finally:
            await db.close()

    return _fetch_live_fleet


@router.get(
    "/live",
    response_model=LiveFleetResponse,
    summary="Consolidated Live Fleet Snapshot",
    description=(
        "Return the consolidated live snapshot of the organization fleet. "
        "force_refresh=true requires admin scope and is globally debounced to 15 seconds."
    ),
)
async def get_live_fleet(
    request: Request,
    caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
    force_refresh: Annotated[
        bool,
        Query(description="Admin-only cache bypass (globally debounced to 15 seconds)"),
    ] = False,
    status: Annotated[
        AircraftState | None,
        Query(description="Optional filter by aircraft state (STOPPED, IN_FLIGHT, ON_GROUND)"),
    ] = None,
) -> LiveFleetResponse:
    """Serve consolidated live fleet telemetry from cache or upstream fusion."""
    effective_force_refresh = False
    if force_refresh and caller.is_admin:
        lock = _get_force_refresh_lock(request)
        async with lock:
            now = clock()
            last_refresh: float | None = getattr(
                request.app.state, "last_fleet_force_refresh_at", None
            )
            if last_refresh is None or (now - last_refresh) >= FORCE_REFRESH_DEBOUNCE_SECONDS:
                effective_force_refresh = True
                request.app.state.last_fleet_force_refresh_at = now

    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        fleet_fetcher,
        ttl=ttl,
        force_refresh=effective_force_refresh,
    )

    snapshot = lookup.value
    if status is not None:
        filtered_aircraft = [ac for ac in snapshot.aircraft if ac.state == status]
        snapshot = snapshot.model_copy(update={"aircraft": filtered_aircraft})

    return LiveFleetResponse(
        success=True,
        data=snapshot,
        meta=_build_meta(request, lookup),
    )


def _build_meta(request: Request, lookup: CacheLookupResult[LiveFleetSnapshot]) -> ResponseMeta:
    return ResponseMeta(
        cached=lookup.status in ("hit", "stale"),
        cache_age_seconds=round(lookup.age_seconds, 3),
        timestamp=current_iso_timestamp(),
        request_id=get_request_id(request),
    )


@router.get(
    "/stopped",
    response_model=StoppedFleetResponse,
    summary="Stopped / Holding Aircraft",
    description="Return only aircraft currently stopped in the air (is_stopped == True) with human-readable duration strings.",
)
async def get_stopped_fleet(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
) -> StoppedFleetResponse:
    """Return stopped aircraft requiring pilot intervention from the live fleet snapshot."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        fleet_fetcher,
        ttl=ttl,
    )

    stopped_items = [
        StoppedAircraftItem(
            aircraft_id=ac.aircraft_id,
            registration=ac.registration,
            stopped_since=ac.stopped_since,
            stopped_duration_seconds=ac.stopped_duration_seconds,
            stopped_display_time=ac.stopped_display_time,
            stopped_at_tod=ac.stopped_at_tod,
            telemetry=ac.telemetry,
            last_pilot=ac.pilot,
            active_schedule=ac.active_schedule,
        )
        for ac in lookup.value.aircraft
        if ac.is_stopped
    ]

    return StoppedFleetResponse(
        success=True,
        data=StoppedFleetData(
            count=len(stopped_items),
            stopped_aircraft=stopped_items,
        ),
        meta=_build_meta(request, lookup),
    )


def _normalize_reg_lookup(value: str) -> str:
    return value.strip().replace("-", "").replace(" ", "").upper()


@router.get(
    "/aircraft/{registration_or_id}",
    response_model=AircraftDetailResponse,
    summary="Single Aircraft Detail",
    description="Return telemetry, persistence state, and schedule status for a single aircraft by case-insensitive registration or UUID.",
)
async def get_aircraft_detail(
    registration_or_id: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
) -> AircraftDetailResponse:
    """Lookup a single organization aircraft by registration or UUID."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        fleet_fetcher,
        ttl=ttl,
    )

    raw_query = registration_or_id.strip()
    raw_query_lower = raw_query.lower()
    norm_reg = _normalize_reg_lookup(raw_query)

    matched = next(
        (
            ac
            for ac in lookup.value.aircraft
            if ac.aircraft_id.lower() == raw_query_lower
            or _normalize_reg_lookup(ac.registration) == norm_reg
        ),
        None,
    )
    if matched is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    return AircraftDetailResponse(
        success=True,
        data=matched,
        meta=_build_meta(request, lookup),
    )
