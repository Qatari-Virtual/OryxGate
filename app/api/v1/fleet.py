"""Live fleet REST endpoints and snapshot caching guardrails (TASK-5.1 - TASK-5.3)."""

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime
from typing import Annotated, Any, Protocol

import orjson
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache, CacheLookupResult
from app.core.exceptions import MonitorStoreError, current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token, require_scope
from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    OrganizationScheduleItem,
    PilotMetadata,
    ScheduleMetadata,
)
from app.models.health import ResponseMeta
from app.models.monitors import OPEN, MonitorLifecycle, MonitorSnapshot
from app.models.oauth import IFLiveTokensModel, normalize_utc_datetime
from app.repositories.monitors import MonitorsRepository, utc_now
from app.services.airports import load_airport_coords
from app.services.fleet_fusion import (
    FleetEvent,
    FleetEventTracker,
    FleetEventType,
    LiveFleetService,
    extract_schedule_crew,
    is_inactive_schedule_status,
    normalize_schedule_status,
)
from app.services.monitor_worker import can_run_timer, flight_snapshot, takeoff_monitor
from app.services.parked_positions import remember_and_fill
from app.services.schedule_reorder import ReorderError, reorder_schedules
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

LIVE_SNAPSHOT_CACHE_KEY = "fleet:live:snapshot"
logger = logging.getLogger("oryxgate.api.fleet")
FORCE_REFRESH_DEBOUNCE_SECONDS = 15.0
# How often callers may ask for fresh data. Each time costs a round of upstream calls.
REFRESH_DEBOUNCE_SECONDS = 30
# What changes from minute to minute. The roster, sessions and parked tracks stay.
_LIVE_KEY_PREFIXES = (
    LIVE_SNAPSHOT_CACHE_KEY,
    "upstream:v3:schedules",
    "upstream:v3:position:",
    "upstream:v2:flights:",
    "upstream:v2:route:",
)
MIN_LIVE_FLIGHTS_TTL_SECONDS = 20.0
PARKED_ROUTE_TTL_SECONDS = 600.0
HANGAR_ROUTE_TTL_SECONDS = 3600.0
WARMER_IDLE_TIMEOUT_SECONDS = 180.0

FleetFetcher = Callable[[], Awaitable[LiveFleetSnapshot]]


class FleetCacheWarmer:
    """Traffic-gated background refresher that keeps the live snapshot warm while active."""

    def __init__(
        self,
        *,
        refresh_interval: float | None = None,
        idle_timeout_seconds: float = WARMER_IDLE_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._refresh_interval = refresh_interval
        self._idle_timeout_seconds = idle_timeout_seconds
        self._clock = clock
        self._last_activity: float = 0.0
        self._cache: AsyncTTLCache | None = None
        self._fetcher: FleetFetcher | None = None
        self._ttl: float = MIN_LIVE_FLIGHTS_TTL_SECONDS
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        """Return True if the background warmer task is currently active."""
        return self._task is not None and not self._task.done()

    def record_activity(
        self,
        *,
        cache: AsyncTTLCache,
        fetcher: FleetFetcher,
        ttl: float,
    ) -> None:
        """Record a client request and ensure the background warmer is running."""
        self._last_activity = self._clock()
        self._cache = cache
        self._fetcher = fetcher
        self._ttl = ttl
        if not self.is_running:
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            interval = (
                self._refresh_interval
                if self._refresh_interval is not None
                else max(15.0, self._ttl - 2.0)
            )
            await asyncio.sleep(interval)
            if (self._clock() - self._last_activity) > self._idle_timeout_seconds:
                logger.info(
                    "Fleet cache warmer stopping after %.0fs of inactivity",
                    self._idle_timeout_seconds,
                )
                return
            if self._fetcher is None or self._cache is None:
                return
            try:
                snapshot = await self._fetcher()
                self._cache.set(LIVE_SNAPSHOT_CACHE_KEY, snapshot, ttl=self._ttl)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background fleet cache refresh failed: %s", exc)

    async def stop(self) -> None:
        """Cancel and await the background warmer task if running."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None


def _get_fleet_warmer(request: Request, clock: Callable[[], float]) -> FleetCacheWarmer:
    warmer: FleetCacheWarmer | None = getattr(request.app.state, "fleet_warmer", None)
    if warmer is None:
        warmer = FleetCacheWarmer(clock=clock)
        request.app.state.fleet_warmer = warmer
    return warmer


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
    last_pilot: PilotMetadata | None = Field(default=None, description="Last-known pilot metadata")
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


class FleetEventsData(BaseModel):
    """Payload data for GET /api/v1/fleet/events."""

    count: int = Field(..., ge=0, description="Number of returned events")
    events: list[FleetEvent] = Field(
        default_factory=list, description="Newest-first state-transition events"
    )


class FleetEventsResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/events."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: FleetEventsData = Field(..., description="Fleet events payload")
    meta: ResponseMeta = Field(..., description="Response metadata")


class FleetSchedulesData(BaseModel):
    """Payload data for GET /api/v1/fleet/schedules and /aircraft/{id}/schedules."""

    count: int = Field(..., ge=0, description="Number of returned schedules")
    schedules: list[OrganizationScheduleItem] = Field(
        default_factory=list, description="Matching organization schedules"
    )


class FleetSchedulesResponse(BaseModel):
    """Standard response envelope for fleet schedule listing endpoints."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: FleetSchedulesData = Field(..., description="Fleet schedules payload")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


def _get_fleet_event_tracker(request: Request) -> FleetEventTracker:
    tracker = getattr(request.app.state, "fleet_event_tracker", None)
    if not isinstance(tracker, FleetEventTracker):
        tracker = FleetEventTracker()
        request.app.state.fleet_event_tracker = tracker
    return tracker


def wrap_tracked_fetcher(request: Request, fleet_fetcher: FleetFetcher) -> FleetFetcher:
    tracker = _get_fleet_event_tracker(request)

    async def _tracked() -> LiveFleetSnapshot:
        snapshot = await fleet_fetcher()
        tracker.record_snapshot(snapshot)
        return snapshot

    return _tracked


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


def get_server_token_provider(
    request: Request,
    settings: Settings,
) -> ServerTokenProvider | None:
    """Return a shared app-level ServerTokenProvider when client_id and client_secret are set."""
    if not (settings.if_client_id and settings.if_client_secret is not None):
        return None
    provider = getattr(request.app.state, "if_server_token_provider", None)
    if not isinstance(provider, ServerTokenProvider):
        provider = ServerTokenProvider(
            client_id=settings.if_client_id,
            client_secret=settings.if_client_secret.get_secret_value(),
            auth_base_url=settings.if_auth_base_url,
        )
        request.app.state.if_server_token_provider = provider
    return provider


def get_app_db(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> DatabaseManager:
    """Return the shared DatabaseManager pool bound to app.state."""
    db: DatabaseManager | None = getattr(request.app.state, "db", None)
    if db is None:
        db = DatabaseManager(settings)
        request.app.state.db = db
    return db


def _get_last_multiplayer_refs(request: Request) -> dict[str, tuple[str, str]]:
    refs: dict[str, tuple[str, str]] | None = getattr(
        request.app.state, "fleet_last_multiplayer_refs", None
    )
    if refs is None:
        refs = {}
        request.app.state.fleet_last_multiplayer_refs = refs
    return refs


def get_fleet_fetcher(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> FleetFetcher:
    """Build the default upstream live fleet fetcher using IFLiveClient and LiveFleetService."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    server_token_provider = get_server_token_provider(request, settings)
    last_multiplayer_refs = _get_last_multiplayer_refs(request)

    async def _fetch_live_fleet() -> LiveFleetSnapshot:
        await db.connect()
        tokens_model = IFLiveTokensModel(db)
        token_manager = TokenManager(
            tokens_model,
            client_id=settings.if_client_id,
            client_secret=(
                settings.if_client_secret.get_secret_value()
                if settings.if_client_secret is not None
                else None
            ),
            auth_base_url=settings.if_auth_base_url,
            cooldowns=cooldowns,
        )
        async with IFLiveClient(
            token_manager,
            organization_id=settings.if_organization_id,
            server_token_provider=server_token_provider,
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

            known_org_member_ids: set[str] | None = None
            try:
                members_res = await cache.get_or_fetch(
                    "upstream:v3:members",
                    if_client.list_organization_members,
                    ttl=max(300.0, float(settings.cache_ttl_roster)),
                )
                known_org_member_ids = {
                    str(m["userId"])
                    for m in members_res.value
                    if isinstance(m, dict) and m.get("userId")
                }
            except Exception as exc:
                logger.warning(
                    "Unable to fetch organization members; proceeding without org member set: %s",
                    exc,
                )

            schedules_by_aircraft: dict[str, list[dict[str, Any]]] = {}
            for sched in schedules_list:
                ac_id = str(sched.get("aircraftId") or sched.get("aircraft_id") or "")
                if ac_id:
                    schedules_by_aircraft.setdefault(ac_id, []).append(sched)

            # Fetch multiplayer flights before per-aircraft /position calls so
            # live flight matching is never starved by position burst rate limits.
            candidate_flights: list[dict[str, Any]] = []
            for session in sessions_list:
                session_id = str(session.get("id") or session.get("sessionId") or "")
                if not session_id:
                    continue
                session_name = session.get("name")

                async def _fetch_session_flights(
                    sid: str = session_id,
                ) -> list[dict[str, Any]]:
                    return await if_client.get_flights(sid)

                try:
                    flights_res = await cache.get_or_fetch(
                        f"upstream:v2:flights:{session_id}",
                        _fetch_session_flights,
                        ttl=max(
                            MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights)
                        ),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch flights for session %s (%s): %s",
                        session_id,
                        session_name,
                        exc,
                    )
                    continue
                for flt in flights_res.value:
                    enriched = dict(flt)
                    if "sessionId" not in enriched and "session_id" not in enriched:
                        enriched["sessionId"] = session_id
                    if session_name and "sessionName" not in enriched and "session_name" not in enriched:
                        enriched["sessionName"] = session_name
                    candidate_flights.append(enriched)

            service = LiveFleetService(last_multiplayer_refs=last_multiplayer_refs)
            matched_p0, claimed_p0 = service.run_pass_0(
                aircraft_list=aircraft_list,
                candidate_flights=candidate_flights,
            )
            matched_p1, _claimed_p1 = service.run_pass_1(
                aircraft_list=aircraft_list,
                candidate_flights=candidate_flights,
                schedules_by_aircraft=schedules_by_aircraft,
                known_org_member_ids=known_org_member_ids,
                already_matched_aircraft=matched_p0,
                claimed_v2_flight_ids=claimed_p0,
            )

            pos_semaphore = asyncio.Semaphore(4)

            async def _fetch_position_for_aircraft(
                ac: dict[str, Any],
            ) -> tuple[str, dict[str, Any] | None]:
                ac_id = str(ac.get("id") or ac.get("aircraft_id") or "")
                if not ac_id or ac_id in matched_p1:
                    return ac_id, None
                vis = ac.get("visibility")
                if vis == 2 or str(vis).strip().upper() in ("2", "HANGARED"):
                    return ac_id, None

                async def _get_pos(aid: str = ac_id) -> dict[str, Any]:
                    async with pos_semaphore:
                        return await if_client.get_aircraft_position(aid)

                try:
                    pos_res = await cache.get_or_fetch(
                        f"upstream:v3:position:{ac_id}",
                        _get_pos,
                        ttl=max(30.0, float(settings.cache_ttl_positions)),
                    )
                    return ac_id, pos_res.value
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch v3 position for aircraft %s: %s",
                        ac_id,
                        exc,
                    )
                    return ac_id, None

            pos_results = await asyncio.gather(
                *(_fetch_position_for_aircraft(ac) for ac in aircraft_list)
            )
            v3_positions_by_aircraft: dict[str, dict[str, Any]] = {
                ac_id: pos for ac_id, pos in pos_results if ac_id and pos is not None
            }

            async def _cached_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
                async def _fetch_route() -> list[dict[str, Any]]:
                    return await if_client.get_flight_route(session_id, flight_id)

                route_res = await cache.get_or_fetch(
                    f"upstream:v2:route:{session_id}:{flight_id}",
                    _fetch_route,
                    ttl=max(60.0, float(settings.cache_ttl_route)),
                )
                return list(route_res.value)

            # A parked aircraft's track no longer changes, so it can be kept much longer.
            async def _parked_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
                async def _fetch_route() -> list[dict[str, Any]]:
                    return await if_client.get_flight_route(session_id, flight_id)

                route_res = await cache.get_or_fetch(
                    f"upstream:v2:parked-route:{session_id}:{flight_id}",
                    _fetch_route,
                    ttl=PARKED_ROUTE_TTL_SECONDS,
                )
                return list(route_res.value)

            # Failures are cached too, so a track that is gone is not asked for on every refresh.
            async def _hangar_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
                async def _fetch_route() -> list[dict[str, Any]]:
                    try:
                        return await if_client.get_flight_route(session_id, flight_id)
                    except Exception as exc:
                        logger.info("No track for hangared aircraft %s: %s", flight_id, exc)
                        return []

                route_res = await cache.get_or_fetch(
                    f"upstream:v2:hangar-route:{flight_id}",
                    _fetch_route,
                    ttl=HANGAR_ROUTE_TTL_SECONDS,
                )
                return list(route_res.value)

            # Any open session serves the track of a flight that has left.
            route_session = next(
                (s for s in sessions_list if "expert" in str(s.get("name") or "").lower()),
                sessions_list[0] if sessions_list else {},
            )

            snapshot = await service.fuse_fleet(
                aircraft_list=aircraft_list,
                candidate_flights=candidate_flights,
                schedules_by_aircraft=schedules_by_aircraft,
                known_org_member_ids=known_org_member_ids,
                v3_positions_by_aircraft=v3_positions_by_aircraft,
                airport_coords=load_airport_coords(),
                get_flight_route=_cached_route,
                get_parked_route=_parked_route,
                get_hangar_route=_hangar_route,
                route_session_id=str(
                    route_session.get("id") or route_session.get("sessionId") or ""
                )
                or None,
            )
            return remember_and_fill(cache, snapshot)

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
    tracked_fetcher = wrap_tracked_fetcher(request, fleet_fetcher)
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        tracked_fetcher,
        ttl=ttl,
        force_refresh=effective_force_refresh,
    )
    _get_fleet_warmer(request, clock).record_activity(
        cache=cache,
        fetcher=tracked_fetcher,
        ttl=ttl,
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


def _build_meta(request: Request, lookup: CacheLookupResult[Any]) -> ResponseMeta:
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
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
) -> StoppedFleetResponse:
    """Return stopped aircraft requiring pilot intervention from the live fleet snapshot."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    tracked_fetcher = wrap_tracked_fetcher(request, fleet_fetcher)
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        tracked_fetcher,
        ttl=ttl,
    )
    _get_fleet_warmer(request, clock).record_activity(
        cache=cache,
        fetcher=tracked_fetcher,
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
    tracked_fetcher = wrap_tracked_fetcher(request, fleet_fetcher)
    lookup = await cache.get_or_fetch(
        LIVE_SNAPSHOT_CACHE_KEY,
        tracked_fetcher,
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


class ClaimAircraftRequest(BaseModel):
    """Request body for POST /api/v1/fleet/aircraft/{registration_or_id}/claim."""

    pilot_if_user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID")
    schedule_id: str | None = Field(default=None, description="Existing open schedule UUID")
    callsign: str | None = Field(default=None, description="Callsign for ad-hoc schedule creation")
    origin_icao: str | None = Field(default=None, description="Origin ICAO for ad-hoc schedule")
    destination_icao: str | None = Field(
        default=None, description="Destination ICAO for ad-hoc schedule"
    )
    flight_type: int = Field(
        default=1,
        ge=0,
        le=12,
        description="Infinite Flight PersistentFlightType for ad-hoc schedule creation "
        "(1 passenger, 3 cargo); backward compatible",
    )
    briefing: str | None = Field(
        default=None,
        max_length=4000,
        description="Optional briefing text for ad-hoc schedule creation",
    )


class ClaimAircraftData(BaseModel):
    """Response data for POST /api/v1/fleet/aircraft/{registration_or_id}/claim."""

    aircraft_id: str
    registration: str
    schedule_id: str
    assigned_pilot_if_user_id: str
    status: str = "CLAIMED"


class ClaimAircraftResponse(BaseModel):
    """Standard response envelope for claiming an aircraft."""

    success: bool = True
    data: ClaimAircraftData
    meta: ResponseMeta


class TakeoverAircraftRequest(BaseModel):
    """Request body for POST /api/v1/fleet/aircraft/{registration_or_id}/takeover."""

    pilot_if_user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID")


class ReleaseAircraftRequest(BaseModel):
    """Request body for POST /api/v1/fleet/aircraft/{registration_or_id}/release."""

    pilot_if_user_id: str | None = Field(
        default=None, description="Infinite Flight user UUID to unassign"
    )
    schedule_id: str | None = Field(default=None, description="Schedule UUID to release")
    reason: str | None = Field(default=None, description="Optional release reason")


class ReleaseAircraftData(BaseModel):
    """Response data for POST /api/v1/fleet/aircraft/{registration_or_id}/release."""

    aircraft_id: str
    registration: str
    released_schedule_id: str
    status: str = "AVAILABLE"


class ReleaseAircraftResponse(BaseModel):
    """Standard response envelope for releasing an aircraft."""

    success: bool = True
    data: ReleaseAircraftData
    meta: ResponseMeta


class ReorderSchedulesRequest(BaseModel):
    """Request body for POST /api/v1/fleet/aircraft/{registration_or_id}/schedules/reorder."""

    schedule_ids: list[str] = Field(
        ..., min_length=1, description="Schedule UUIDs, in the order they should be flown"
    )

    @field_validator("schedule_ids")
    @classmethod
    def no_repeats(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("schedule_ids must not repeat")
        return value


class ReorderSchedulesData(BaseModel):
    """Response data for a schedule reorder."""

    aircraft_id: str
    registration: str
    schedule_ids: list[str]
    after_id: str | None = Field(..., description="Schedule they now sit below, if any")
    moved: bool = Field(..., description="False when they were already in place")


class ReorderSchedulesResponse(BaseModel):
    """Standard response envelope for a schedule reorder."""

    success: bool = True
    data: ReorderSchedulesData
    meta: ResponseMeta


def _schedule_time_or_none(value: Any) -> datetime | None:
    """Normalize an IF v3 schedule time; timeless sentinel (year 1) maps to None."""
    if value is None or value == "":
        return None
    try:
        parsed = normalize_utc_datetime(value)
    except (ValueError, TypeError):
        return None
    if parsed.year <= 1:
        return None
    return parsed


def _record_is_timeless(record: dict[str, Any]) -> bool:
    """Derive whether a raw IF v3 schedule record is timeless."""
    raw = record.get("isTimeless")
    if isinstance(raw, bool):
        return raw
    departure = _schedule_time_or_none(record.get("scheduledDepartureUtc"))
    arrival = _schedule_time_or_none(record.get("scheduledArrivalUtc"))
    return departure is None and arrival is None


def _existing_flight_plan(record: dict[str, Any]) -> Any:
    """Return the schedule's stored flightPlan for resending on update.

    Infinite Flight stores the plan as a JSON string; parse it back to the
    object the update body expects. A plain route string is sent as-is, and a
    missing plan returns None (nothing is sent).
    """
    raw = record.get("flightPlan")
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            return orjson.loads(raw)
        except orjson.JSONDecodeError:
            return raw
    return raw


_IN_FLIGHT_SCHEDULE_STATUSES = frozenset(
    {"InFlight", "Diverted", "TaxiingToRunway", "TaxiingToParking"}
)


def _schedule_failure_detail(exc: BaseException) -> str:
    """Human-readable per-leg failure detail for multi-leg create responses."""
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return str(exc) or "Infinite Flight could not create the leg."


class ScheduleCrewAssignment(BaseModel):
    """Crew entry of a schedule create request (#102)."""

    pilot_if_user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID")
    role: int = Field(
        default=0,
        ge=0,
        le=1,
        description="Crew role: 0 = Captain, 1 = First Officer",
    )


def _no_repeated_crew_pilots(value: list[ScheduleCrewAssignment]) -> list[ScheduleCrewAssignment]:
    pilot_ids = [member.pilot_if_user_id for member in value]
    if len(set(pilot_ids)) != len(pilot_ids):
        raise ValueError("crew must not repeat a pilot_if_user_id")
    return value


def _require_valid_times(
    is_timeless: bool,
    departure: datetime | None,
    arrival: datetime | None,
) -> None:
    """A timeless leg carries no times; a timed leg needs both, arrival strictly after."""
    if is_timeless:
        if departure is not None or arrival is not None:
            raise ValueError(
                "scheduled_departure_utc and scheduled_arrival_utc cannot be set "
                "when is_timeless is true"
            )
        return
    if departure is None or arrival is None:
        raise ValueError(
            "scheduled_departure_utc and scheduled_arrival_utc are required "
            "when is_timeless is false"
        )
    if arrival <= departure:
        raise ValueError("scheduled_arrival_utc must be after scheduled_departure_utc")


class ScheduleLegRequest(BaseModel):
    """One leg of POST /api/v1/fleet/aircraft/{registration_or_id}/schedules (#102, #107)."""

    callsign: str = Field(..., min_length=1, max_length=32, description="Flight callsign")
    origin_icao: str = Field(..., min_length=1, max_length=8, description="Origin ICAO (1-8)")
    destination_icao: str = Field(..., min_length=1, max_length=8, description="Destination ICAO")
    flight_type: int = Field(
        default=1,
        ge=0,
        le=12,
        description="Infinite Flight PersistentFlightType (1 passenger, 3 cargo)",
    )
    is_timeless: bool = Field(
        default=True, description="Timeless by default; false requires both scheduled times"
    )
    scheduled_departure_utc: datetime | None = Field(
        default=None, description="Planned departure UTC (required when not timeless)"
    )
    scheduled_arrival_utc: datetime | None = Field(
        default=None, description="Planned arrival UTC (required when not timeless)"
    )
    briefing: str | None = Field(default=None, max_length=4000, description="Briefing text")
    crew: list[ScheduleCrewAssignment] = Field(
        default_factory=list, max_length=3, description="At most 3 crew entries"
    )
    move_to_top: bool = Field(
        default=False,
        description="Move the new leg directly below the assigned block so it is flown next",
    )

    @field_validator("scheduled_departure_utc", "scheduled_arrival_utc", mode="before")
    @classmethod
    def _normalize_time(cls, v: Any) -> datetime | None:
        if v is None or v == "":
            return None
        return normalize_utc_datetime(v)

    @field_validator("crew")
    @classmethod
    def _unique_crew(cls, value: list[ScheduleCrewAssignment]) -> list[ScheduleCrewAssignment]:
        return _no_repeated_crew_pilots(value)

    @model_validator(mode="after")
    def _validate_times(self) -> "ScheduleLegRequest":
        _require_valid_times(
            self.is_timeless, self.scheduled_departure_utc, self.scheduled_arrival_utc
        )
        return self


class CreateAircraftSchedulesRequest(BaseModel):
    """Request body for POST /api/v1/fleet/aircraft/{registration_or_id}/schedules.

    Accepts either a single flat leg (the #102 cargo dispatch shape) or an
    ordered `legs` array for the staff planner (#107) — never both.
    """

    callsign: str | None = Field(default=None, min_length=1, max_length=32)
    origin_icao: str | None = Field(default=None, min_length=1, max_length=8)
    destination_icao: str | None = Field(default=None, min_length=1, max_length=8)
    flight_type: int = Field(default=1, ge=0, le=12)
    is_timeless: bool = True
    scheduled_departure_utc: datetime | None = None
    scheduled_arrival_utc: datetime | None = None
    briefing: str | None = Field(default=None, max_length=4000)
    crew: list[ScheduleCrewAssignment] = Field(default_factory=list, max_length=3)
    move_to_top: bool = False
    legs: list[ScheduleLegRequest] | None = Field(
        default=None,
        description="Ordered legs for one aircraft; mutually exclusive with the flat fields",
    )

    @field_validator("scheduled_departure_utc", "scheduled_arrival_utc", mode="before")
    @classmethod
    def _normalize_time(cls, v: Any) -> datetime | None:
        if v is None or v == "":
            return None
        return normalize_utc_datetime(v)

    @field_validator("crew")
    @classmethod
    def _unique_crew(cls, value: list[ScheduleCrewAssignment]) -> list[ScheduleCrewAssignment]:
        return _no_repeated_crew_pilots(value)

    def _flat_fields_set(self) -> bool:
        return bool(
            self.callsign
            or self.origin_icao
            or self.destination_icao
            or self.briefing
            or self.crew
            or self.move_to_top
            or not self.is_timeless
            or self.flight_type != 1
            or self.scheduled_departure_utc is not None
            or self.scheduled_arrival_utc is not None
        )

    @model_validator(mode="after")
    def _validate_body_shape(self) -> "CreateAircraftSchedulesRequest":
        if self.legs is not None:
            if not self.legs:
                raise ValueError("legs must contain at least one leg")
            if self._flat_fields_set():
                raise ValueError("Provide either a single leg's fields or 'legs', not both")
        elif not (self.callsign and self.origin_icao and self.destination_icao):
            raise ValueError(
                "A single leg requires callsign, origin_icao, and destination_icao (or use 'legs')"
            )
        else:
            _require_valid_times(
                self.is_timeless, self.scheduled_departure_utc, self.scheduled_arrival_utc
            )
        return self

    def effective_legs(self) -> list[ScheduleLegRequest]:
        """Return the legs to create: the `legs` array or one leg from the flat fields."""
        if self.legs is not None:
            return self.legs
        return [
            ScheduleLegRequest(
                callsign=self.callsign or "",
                origin_icao=self.origin_icao or "",
                destination_icao=self.destination_icao or "",
                flight_type=self.flight_type,
                is_timeless=self.is_timeless,
                scheduled_departure_utc=self.scheduled_departure_utc,
                scheduled_arrival_utc=self.scheduled_arrival_utc,
                briefing=self.briefing,
                crew=list(self.crew),
                move_to_top=self.move_to_top,
            )
        ]


class ScheduleCrewAssignmentData(BaseModel):
    """Echo of a crew entry in schedule create responses."""

    pilot_if_user_id: str
    role: int


class CreatedScheduleLegResult(BaseModel):
    """Per-leg result of POST /api/v1/fleet/aircraft/{registration_or_id}/schedules."""

    index: int = Field(..., description="Zero-based position of the leg in the request")
    status: str = Field(..., description="'created' or 'failed'")
    schedule_id: str | None = Field(default=None, description="Created schedule UUID")
    callsign: str | None = Field(default=None, description="Requested callsign")
    flight_type: int | None = Field(default=None, description="Requested flight type")
    is_timeless: bool | None = Field(default=None, description="Requested timeless flag")
    scheduled_departure_utc: datetime | None = Field(default=None)
    scheduled_arrival_utc: datetime | None = Field(default=None)
    crew: list[ScheduleCrewAssignmentData] = Field(default_factory=list)
    moved: bool = Field(default=False, description="Whether the leg was moved up the queue")
    detail: str | None = Field(default=None, description="Failure reason when status is 'failed'")


class CreateAircraftScheduleData(BaseModel):
    """Response data for the flat single-leg create form (#102)."""

    aircraft_id: str
    registration: str
    schedule_id: str
    flight_type: int
    is_timeless: bool
    scheduled_departure_utc: datetime | None = None
    scheduled_arrival_utc: datetime | None = None
    crew: list[ScheduleCrewAssignmentData] = Field(default_factory=list)
    moved: bool = Field(
        default=False, description="False when move_to_top was not requested or already in place"
    )


class CreateAircraftScheduleResponse(BaseModel):
    """Standard response envelope for the flat single-leg create form."""

    success: bool = True
    data: CreateAircraftScheduleData
    meta: ResponseMeta


class CreateAircraftSchedulesData(BaseModel):
    """Response data for the multi-leg create form (#107)."""

    aircraft_id: str
    registration: str
    created_count: int = Field(..., ge=0)
    failed_count: int = Field(..., ge=0)
    legs: list[CreatedScheduleLegResult] = Field(
        default_factory=list,
        description="One entry per processed leg, in order; stops at the first failure",
    )


class CreateAircraftSchedulesResponse(BaseModel):
    """Standard response envelope for the multi-leg create form."""

    success: bool = True
    data: CreateAircraftSchedulesData
    meta: ResponseMeta


class UpdateScheduleRequest(BaseModel):
    """Request body for PUT /api/v1/fleet/schedules/{schedule_id} (#107).

    Same body as create; `flight_type`, `is_timeless`, and `briefing` keep their
    current values when omitted. Times are validated against the leg's merged
    values in the endpoint: making the leg timed (`is_timeless: false`)
    requires both times (the other one can be inherited from the leg), and a
    leg that stays timeless cannot carry times.
    """

    callsign: str = Field(..., min_length=1, max_length=32)
    origin_icao: str = Field(..., min_length=1, max_length=8)
    destination_icao: str = Field(..., min_length=1, max_length=8)
    flight_type: int | None = Field(default=None, ge=0, le=12)
    is_timeless: bool | None = Field(
        default=None, description="Omitted keeps the current value; false requires both times"
    )
    scheduled_departure_utc: datetime | None = None
    scheduled_arrival_utc: datetime | None = None
    briefing: str | None = Field(default=None, max_length=4000)

    @field_validator("scheduled_departure_utc", "scheduled_arrival_utc", mode="before")
    @classmethod
    def _normalize_time(cls, v: Any) -> datetime | None:
        if v is None or v == "":
            return None
        return normalize_utc_datetime(v)


class UpdateScheduleData(BaseModel):
    """Response data for PUT /api/v1/fleet/schedules/{schedule_id}."""

    schedule_id: str
    aircraft_id: str | None = None
    callsign: str | None = None
    origin_icao: str | None = None
    destination_icao: str | None = None
    flight_type: int | None = None
    is_timeless: bool | None = None
    scheduled_departure_utc: datetime | None = None
    scheduled_arrival_utc: datetime | None = None
    status: str | None = None

    @field_validator("scheduled_departure_utc", "scheduled_arrival_utc", mode="before")
    @classmethod
    def _normalize_time(cls, v: Any) -> datetime | None:
        return _schedule_time_or_none(v)


class UpdateScheduleResponse(BaseModel):
    """Standard response envelope for PUT /api/v1/fleet/schedules/{schedule_id}."""

    success: bool = True
    data: UpdateScheduleData
    meta: ResponseMeta


class DeleteScheduleData(BaseModel):
    """Response data for DELETE /api/v1/fleet/schedules/{schedule_id}."""

    schedule_id: str
    aircraft_id: str | None = None
    deleted: bool = True


class DeleteScheduleResponse(BaseModel):
    """Standard response envelope for DELETE /api/v1/fleet/schedules/{schedule_id}."""

    success: bool = True
    data: DeleteScheduleData
    meta: ResponseMeta


class FleetClaimProvider(Protocol):
    """Provider interface for resolving aircraft and updating IF v3 schedule crew."""

    async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None: ...

    async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str] | None: ...

    async def create_schedule(
        self,
        aircraft_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | None = None,
        scheduled_arrival_utc: datetime | None = None,
    ) -> str: ...

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | None = None,
        scheduled_arrival_utc: datetime | None = None,
        flight_plan: Any | None = None,
    ) -> dict[str, Any]: ...

    async def delete_schedule(self, schedule_id: str) -> bool: ...

    async def assign_crew(
        self, schedule_id: str, pilot_if_user_id: str, *, role: int = 0
    ) -> None: ...

    async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None: ...

    async def list_schedules(self) -> list[dict[str, Any]]: ...

    async def move_schedule(
        self, aircraft_id: str, schedule_id: str, after_id: str | None
    ) -> bool: ...


class _DefaultFleetClaimProvider:
    """Default IFLiveClient-backed claim/release provider using rotating admin tokens."""

    def __init__(
        self,
        *,
        settings: Settings,
        cache: AsyncTTLCache,
        fleet_fetcher: FleetFetcher,
        db: DatabaseManager,
        cooldowns: dict[int, float] | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._fleet_fetcher = fleet_fetcher
        self._db = db
        self._cooldowns = cooldowns

    async def _run_with_client(
        self,
        fn: Callable[[IFLiveClient], Awaitable[Any]],
    ) -> Any:
        await self._db.connect()
        tokens_model = IFLiveTokensModel(self._db)
        token_manager = TokenManager(
            tokens_model,
            client_id=self._settings.if_client_id,
            client_secret=(
                self._settings.if_client_secret.get_secret_value()
                if self._settings.if_client_secret is not None
                else None
            ),
            auth_base_url=self._settings.if_auth_base_url,
            cooldowns=self._cooldowns,
        )
        async with IFLiveClient(
            token_manager,
            organization_id=self._settings.if_organization_id,
        ) as if_client:
            return await fn(if_client)

    async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None:
        ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(self._settings.cache_ttl_flights))
        lookup = await self._cache.get_or_fetch(
            LIVE_SNAPSHOT_CACHE_KEY,
            self._fleet_fetcher,
            ttl=ttl,
        )
        raw_query = registration_or_id.strip()
        raw_query_lower = raw_query.lower()
        norm_reg = _normalize_reg_lookup(raw_query)
        return next(
            (
                ac
                for ac in lookup.value.aircraft
                if ac.aircraft_id.lower() == raw_query_lower
                or _normalize_reg_lookup(ac.registration) == norm_reg
            ),
            None,
        )

    async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str] | None:
        async def _op(if_client: IFLiveClient) -> set[str] | None:
            schedules_res = await self._cache.get_or_fetch(
                "upstream:v3:schedules",
                if_client.list_organization_schedules,
                ttl=max(60.0, float(self._settings.cache_ttl_schedules)),
            )
            for s in schedules_res.value:
                if not isinstance(s, dict):
                    continue
                if (
                    str(s.get("id") or "") == schedule_id
                    and str(s.get("aircraftId") or s.get("aircraft_id") or "") == aircraft_id
                ):
                    raw_crew = s.get("crew")
                    if not isinstance(raw_crew, list):
                        return set()
                    return {
                        str(c.get("userId") or c.get("user_id"))
                        for c in raw_crew
                        if isinstance(c, dict) and (c.get("userId") or c.get("user_id"))
                    }
            return None

        crew: set[str] | None = await self._run_with_client(_op)
        return crew

    async def create_schedule(
        self,
        aircraft_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | None = None,
        scheduled_arrival_utc: datetime | None = None,
    ) -> str:
        async def _op(if_client: IFLiveClient) -> str:
            created = await if_client.create_aircraft_schedule(
                aircraft_id,
                callsign=callsign,
                origin_icao=origin_icao,
                destination_icao=destination_icao,
                flight_type=flight_type,
                is_timeless=is_timeless,
                briefing=briefing,
                scheduled_departure_utc=scheduled_departure_utc,
                scheduled_arrival_utc=scheduled_arrival_utc,
            )
            return str(created.get("id") or "")

        result: str = await self._run_with_client(_op)
        return result

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | None = None,
        scheduled_arrival_utc: datetime | None = None,
        flight_plan: Any | None = None,
    ) -> dict[str, Any]:
        async def _op(if_client: IFLiveClient) -> dict[str, Any]:
            return await if_client.update_aircraft_schedule(
                schedule_id,
                callsign=callsign,
                origin_icao=origin_icao,
                destination_icao=destination_icao,
                flight_type=flight_type,
                is_timeless=is_timeless,
                briefing=briefing,
                scheduled_departure_utc=scheduled_departure_utc,
                scheduled_arrival_utc=scheduled_arrival_utc,
                flight_plan=flight_plan,
            )

        result: dict[str, Any] = await self._run_with_client(_op)
        return result

    async def delete_schedule(self, schedule_id: str) -> bool:
        async def _op(if_client: IFLiveClient) -> bool:
            return await if_client.delete_aircraft_schedule(schedule_id)

        result: bool = await self._run_with_client(_op)
        return result

    async def assign_crew(self, schedule_id: str, pilot_if_user_id: str, *, role: int = 0) -> None:
        async def _op(if_client: IFLiveClient) -> None:
            await if_client.assign_schedule_crew(schedule_id, pilot_if_user_id, role=role)

        await self._run_with_client(_op)

    async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        async def _op(if_client: IFLiveClient) -> None:
            await if_client.remove_schedule_crew(schedule_id, pilot_if_user_id)

        await self._run_with_client(_op)

    async def list_schedules(self) -> list[dict[str, Any]]:
        schedules: list[dict[str, Any]] = await self._run_with_client(
            lambda client: client.list_organization_schedules()
        )
        return schedules

    async def move_schedule(self, aircraft_id: str, schedule_id: str, after_id: str | None) -> bool:
        moved: bool = await self._run_with_client(
            lambda client: client.reorder_aircraft_schedule(
                aircraft_id, schedule_id, after_id=after_id
            )
        )
        return moved


def get_fleet_claim_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> FleetClaimProvider:
    """FastAPI dependency returning the aircraft claim/release provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    return _DefaultFleetClaimProvider(
        settings=settings,
        cache=cache,
        fleet_fetcher=fleet_fetcher,
        db=db,
        cooldowns=cooldowns,
    )


def get_monitors_repository(
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> MonitorsRepository:
    """FastAPI dependency returning the takeoff timer and stopped flight store."""
    return MonitorsRepository(db)


@contextlib.contextmanager
def _keep_going(action: str, schedule_id: str) -> Iterator[None]:
    """The crew already changed in Infinite Flight, so a monitor problem must not fail the request."""
    try:
        yield
    except MonitorStoreError as exc:
        logger.warning("Could not store the %s of schedule %s: %s", action, schedule_id, exc)


async def _resolve_aircraft_schedule_crew(
    provider: FleetClaimProvider,
    aircraft: LiveAircraftState,
    requested_schedule_id: str | None,
) -> tuple[str | None, set[str]]:
    """Resolve schedule ID + assigned crew, verifying ownership on explicit schedule_id."""
    active_crew = {aircraft.pilot.user_id} if aircraft.pilot is not None else set()
    if requested_schedule_id is None:
        if aircraft.active_schedule is None or aircraft.active_schedule.id is None:
            return None, set()
        crew_ids = await provider.get_schedule_crew(
            aircraft.aircraft_id, aircraft.active_schedule.id
        )
        return aircraft.active_schedule.id, (crew_ids if crew_ids is not None else active_crew)

    crew_ids = await provider.get_schedule_crew(aircraft.aircraft_id, requested_schedule_id)
    if crew_ids is not None:
        return requested_schedule_id, crew_ids

    if (
        aircraft.active_schedule is not None
        and aircraft.active_schedule.id == requested_schedule_id
    ):
        return requested_schedule_id, active_crew

    raise HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail=(
            f"Schedule '{requested_schedule_id}' was not found for "
            f"aircraft '{aircraft.registration}'."
        ),
    )


class RefreshData(BaseModel):
    """Payload data for POST /api/v1/fleet/refresh."""

    refreshed: bool = Field(..., description="False when someone refreshed moments ago")
    retry_after_seconds: int = Field(..., ge=0, description="Wait before the next refresh")


class RefreshResponse(BaseModel):
    """Standard response envelope for POST /api/v1/fleet/refresh."""

    success: bool = True
    data: RefreshData
    meta: ResponseMeta


@router.post(
    "/refresh",
    response_model=RefreshResponse,
    summary="Refresh Live Fleet Data",
    description=(
        "Drop cached live data so the next read asks Infinite Flight again "
        "(requires write scope; once every 30 seconds for all callers)."
    ),
)
async def refresh_fleet(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
) -> RefreshResponse:
    """Evict the live entries, unless that happened moments ago."""
    now = clock()
    last: float | None = getattr(request.app.state, "last_fleet_refresh_at", None)
    refreshed = last is None or now - last >= REFRESH_DEBOUNCE_SECONDS
    if refreshed:
        request.app.state.last_fleet_refresh_at = last = now
        for prefix in _LIVE_KEY_PREFIXES:
            cache.invalidate_prefix(prefix)

    return RefreshResponse(
        data=RefreshData(
            refreshed=refreshed,
            retry_after_seconds=math.ceil(REFRESH_DEBOUNCE_SECONDS - (now - (last or now))),
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.post(
    "/aircraft/{registration_or_id}/claim",
    response_model=ClaimAircraftResponse,
    summary="Claim Organization Aircraft",
    description="Assign crew to an existing or ad-hoc IF v3 schedule (requires write scope).",
)
async def claim_aircraft(
    registration_or_id: str,
    body: ClaimAircraftRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
    settings: Annotated[Settings, Depends(get_settings)],
    monitors: Annotated[MonitorsRepository, Depends(get_monitors_repository)],
) -> ClaimAircraftResponse:
    """Claim an organization aircraft by assigning crew to an IF v3 schedule."""
    aircraft = await provider.resolve_aircraft(registration_or_id)
    if aircraft is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    # Persistent org aircraft remain ON_GROUND in multiplayer with the previous pilot attached;
    # only IN_FLIGHT/STOPPED or an assigned schedule crew indicates an active claim.
    is_already_claimed = aircraft.state in (AircraftState.IN_FLIGHT, AircraftState.STOPPED)
    if is_already_claimed:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"Aircraft '{aircraft.registration}' is already claimed.",
        )

    # Serialize with schedule update/delete/reorder/create on this aircraft so a
    # leg cannot be changed between reading its crew and assigning to it.
    async with _get_reorder_lock(request, aircraft.aircraft_id):
        schedule_id, existing_crew = await _resolve_aircraft_schedule_crew(
            provider, aircraft, body.schedule_id
        )
        if schedule_id and existing_crew:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=f"Schedule '{schedule_id}' already has crew assigned.",
            )
        if not schedule_id:
            if not (body.callsign and body.origin_icao and body.destination_icao):
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        "callsign, origin_icao, and destination_icao are required when "
                        "creating an ad-hoc schedule without schedule_id."
                    ),
                )
            schedule_id = await provider.create_schedule(
                aircraft.aircraft_id,
                callsign=body.callsign,
                origin_icao=body.origin_icao,
                destination_icao=body.destination_icao,
                flight_type=body.flight_type,
                briefing=body.briefing,
            )

        await provider.assign_crew(schedule_id, body.pilot_if_user_id)
        cache.invalidate("upstream:v3:schedules")
        cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

        # Stored under the lock, so the worker cannot act on the timer of an earlier claim.
        flight = aircraft.active_schedule
        # With an earlier crewed flight, the worker starts this timer once that one is flown.
        is_next = flight is None or not flight.crew or flight.id == schedule_id
        if settings.monitor_enabled and is_next and can_run_timer(aircraft):
            crew = [body.pilot_if_user_id]
            if flight is not None and flight.id == schedule_id:
                details = flight_snapshot(flight, crew)
            else:
                details = MonitorSnapshot(
                    callsign=body.callsign,
                    origin_icao=body.origin_icao,
                    destination_icao=body.destination_icao,
                    crew_user_ids=crew,
                )
            with _keep_going("takeoff timer", schedule_id):
                await monitors.start(
                    takeoff_monitor(settings, aircraft, schedule_id, details, utc_now())
                )

    return ClaimAircraftResponse(
        success=True,
        data=ClaimAircraftData(
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            schedule_id=schedule_id,
            assigned_pilot_if_user_id=body.pilot_if_user_id,
            status="CLAIMED",
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


async def swap_stopped_crew(
    request: Request,
    provider: FleetClaimProvider,
    cache: AsyncTTLCache,
    registration_or_id: str,
    pilot_if_user_id: str,
    *,
    expected_schedule_id: str | None = None,
) -> tuple[LiveAircraftState, str]:
    """Replace the crew of a flight stopped in the air. Returns the aircraft and its schedule ID.

    Refuses when the flight went on, landed, was taken over, or is not the expected one.
    """
    aircraft = await provider.resolve_aircraft(registration_or_id)
    if aircraft is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    def conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=detail)

    if aircraft.state != AircraftState.STOPPED:
        raise conflict(f"Aircraft '{aircraft.registration}' is not stopped in the air.")
    schedule = aircraft.active_schedule
    flying = (schedule.status or "").replace("_", "").lower() if schedule else ""
    if schedule is None or schedule.id is None or flying not in ("inflight", "diverted"):
        raise conflict(f"Aircraft '{aircraft.registration}' has no flight in progress.")
    if expected_schedule_id is not None and schedule.id != expected_schedule_id:
        raise conflict(f"Aircraft '{aircraft.registration}' is on another flight now.")

    # Serialize with claim and schedule update/delete on this aircraft so the
    # crew cannot change between reading it and replacing it.
    async with _get_reorder_lock(request, aircraft.aircraft_id):
        crew = await provider.get_schedule_crew(aircraft.aircraft_id, schedule.id)
        crew = crew if crew is not None else {member.user_id for member in schedule.crew}
        # A crew without the last pilot means someone already took the flight over.
        if crew and aircraft.pilot is not None and aircraft.pilot.user_id not in crew:
            raise conflict(f"Flight on '{aircraft.registration}' was already taken over.")

        removed: list[str] = []
        try:
            for member in sorted(crew - {pilot_if_user_id}):
                await provider.remove_crew(schedule.id, member)
                removed.append(member)
            if pilot_if_user_id not in crew:
                await provider.assign_crew(schedule.id, pilot_if_user_id)
        except Exception:
            for member in removed:
                try:
                    await provider.assign_crew(schedule.id, member)
                except Exception:
                    logger.exception(
                        "Could not restore crew %s on schedule %s", member, schedule.id
                    )
            raise
        finally:
            cache.invalidate("upstream:v3:schedules")
            cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)
    return aircraft, schedule.id


@router.post(
    "/aircraft/{registration_or_id}/takeover",
    response_model=ClaimAircraftResponse,
    summary="Take Over A Stopped Flight",
    description="Replace the crew of a flight stopped in the air (requires write scope).",
)
async def takeover_aircraft(
    registration_or_id: str,
    body: TakeoverAircraftRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
    settings: Annotated[Settings, Depends(get_settings)],
    monitors: Annotated[MonitorsRepository, Depends(get_monitors_repository)],
) -> ClaimAircraftResponse:
    """Hand a stopped flight to another pilot."""
    aircraft, schedule_id = await swap_stopped_crew(
        request, provider, cache, registration_or_id, body.pilot_if_user_id
    )
    if settings.monitor_enabled:
        with _keep_going("takeover", schedule_id):
            await monitors.claim_stopped(schedule_id, body.pilot_if_user_id)

    return ClaimAircraftResponse(
        success=True,
        data=ClaimAircraftData(
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            schedule_id=schedule_id,
            assigned_pilot_if_user_id=body.pilot_if_user_id,
            status="TAKEN_OVER",
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


def _get_reorder_lock(request: Request, aircraft_id: str) -> asyncio.Lock:
    """One lock per aircraft; the gateway runs a single worker."""
    locks: dict[str, asyncio.Lock] | None = getattr(request.app.state, "reorder_locks", None)
    if locks is None:
        locks = request.app.state.reorder_locks = {}
    return locks.setdefault(aircraft_id, asyncio.Lock())


@router.post(
    "/aircraft/{registration_or_id}/schedules/reorder",
    response_model=ReorderSchedulesResponse,
    summary="Reorder Aircraft Schedules",
    description=(
        "Move open schedules directly below the assigned block, without changing crew "
        "(requires write scope)."
    ),
)
async def reorder_aircraft_schedules(
    registration_or_id: str,
    body: ReorderSchedulesRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
) -> ReorderSchedulesResponse:
    """Put the requested schedules next in line so they can be claimed."""
    aircraft = await provider.resolve_aircraft(registration_or_id)
    if aircraft is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    async with _get_reorder_lock(request, aircraft.aircraft_id):
        try:
            result = await reorder_schedules(provider, aircraft.aircraft_id, body.schedule_ids)
        except ReorderError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        finally:
            cache.invalidate("upstream:v3:schedules")
            cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

    return ReorderSchedulesResponse(
        data=ReorderSchedulesData(
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            schedule_ids=body.schedule_ids,
            after_id=result.after_id,
            moved=result.moved,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


def _leg_result(
    leg: ScheduleLegRequest,
    *,
    index: int,
    status: str,
    schedule_id: str | None = None,
    moved: bool = False,
    detail: str | None = None,
) -> CreatedScheduleLegResult:
    """Build one per-leg create result echoing the request."""
    return CreatedScheduleLegResult(
        index=index,
        status=status,
        schedule_id=schedule_id,
        callsign=leg.callsign,
        flight_type=leg.flight_type,
        is_timeless=leg.is_timeless,
        scheduled_departure_utc=leg.scheduled_departure_utc,
        scheduled_arrival_utc=leg.scheduled_arrival_utc,
        crew=[
            ScheduleCrewAssignmentData(pilot_if_user_id=member.pilot_if_user_id, role=member.role)
            for member in leg.crew
        ]
        if status == "created"
        else [],
        moved=moved,
        detail=detail,
    )


async def _rollback_created_schedule(
    provider: FleetClaimProvider,
    aircraft: LiveAircraftState,
    schedule_id: str,
) -> None:
    """Delete a schedule this request just created; log an orphan when the delete is refused."""
    rolled_back = False
    try:
        rolled_back = await provider.delete_schedule(schedule_id)
    except Exception:
        logger.exception(
            "Could not roll back schedule %s on aircraft %s",
            schedule_id,
            aircraft.registration,
        )
    if not rolled_back:
        logger.error(
            "Schedule %s on aircraft %s could not be rolled back; "
            "it remains as an orphan in Infinite Flight",
            schedule_id,
            aircraft.registration,
        )


async def _create_schedule_legs(
    provider: FleetClaimProvider,
    aircraft: LiveAircraftState,
    legs: list[ScheduleLegRequest],
) -> tuple[list[CreatedScheduleLegResult], BaseException | None]:
    """Create legs in order, reorder the move_to_top ones as one batch, then crew them.

    Every leg is created first; a single reorder call then moves the
    move_to_top legs, in request order, directly below the assigned block (so
    several of them keep their order); crew is assigned only after that,
    because the reorder refuses crewed legs. A leg that was created but cannot
    be completed is deleted again so no orphan remains (#102 rollback safety);
    legs that reached their requested state are kept. Returns one result per
    attempted leg, in order, plus the first failure, if any.
    """
    failure: BaseException | None = None
    pending: list[tuple[int, ScheduleLegRequest, str]] = []
    attempted = 0  # legs whose creation was attempted (successfully or not)

    # Stage A: create every leg in request order, stopping at the first failure.
    for index, leg in enumerate(legs):
        attempted = index + 1
        try:
            schedule_id = await provider.create_schedule(
                aircraft.aircraft_id,
                callsign=leg.callsign,
                origin_icao=leg.origin_icao,
                destination_icao=leg.destination_icao,
                flight_type=leg.flight_type,
                is_timeless=leg.is_timeless,
                briefing=leg.briefing,
                scheduled_departure_utc=leg.scheduled_departure_utc,
                scheduled_arrival_utc=leg.scheduled_arrival_utc,
            )
        except Exception as exc:
            failure = exc
            break
        pending.append((index, leg, schedule_id))

    # Legs that need neither a move nor crew are complete as created.
    complete: set[int] = {i for i, leg, _sid in pending if not leg.move_to_top and not leg.crew}
    moved = False
    batch_broken = False
    error_index: int | None = None
    error_detail: str | None = None

    # Stage B: one reorder call with the move_to_top ids in request order.
    move_ids = [schedule_id for _i, leg, schedule_id in pending if leg.move_to_top]
    if move_ids:
        batch_error: BaseException | None = None
        try:
            reorder = await reorder_schedules(provider, aircraft.aircraft_id, move_ids)
        except ReorderError as exc:
            batch_error = HTTPException(status_code=exc.status_code, detail=exc.detail)
        except Exception as exc:
            batch_error = exc
        else:
            moved = reorder.moved
            complete.update(i for i, leg, _sid in pending if leg.move_to_top)
        if batch_error is not None:
            batch_broken = True
            if failure is None:
                failure = batch_error
            # The first leg the batch could not complete carries the batch error.
            error_index = next(
                (i for i, leg, _sid in pending if i not in complete and leg.move_to_top), None
            )
            error_detail = _schedule_failure_detail(batch_error)

    # Stage C: assign crew for each leg that has any, in request order.
    if not batch_broken:
        for index, leg, schedule_id in pending:
            if not leg.crew:
                continue
            try:
                for member in leg.crew:
                    await provider.assign_crew(
                        schedule_id, member.pilot_if_user_id, role=member.role
                    )
            except Exception as exc:
                batch_broken = True
                error_index = index
                error_detail = _schedule_failure_detail(exc)
                if failure is None:
                    failure = exc
                break
            complete.add(index)

    # Rollback: delete every created leg that did not reach its requested state.
    for index, _leg, schedule_id in pending:
        if index in complete:
            continue
        if failure is not None or batch_broken:
            await _rollback_created_schedule(provider, aircraft, schedule_id)

    # Build one result per attempted leg, in request order.
    results: list[CreatedScheduleLegResult] = []
    for index in range(attempted):
        leg = legs[index]
        entry = next(((i, entry_leg, sid) for (i, entry_leg, sid) in pending if i == index), None)
        if entry is None:
            # This leg's creation failed; later legs were never attempted.
            detail = _schedule_failure_detail(failure) if failure is not None else None
            results.append(_leg_result(leg, index=index, status="failed", detail=detail))
            continue
        _i, _leg, schedule_id = entry
        if index in complete:
            results.append(
                _leg_result(
                    leg,
                    index=index,
                    status="created",
                    schedule_id=schedule_id,
                    moved=moved if leg.move_to_top else False,
                )
            )
        elif index == error_index:
            results.append(_leg_result(leg, index=index, status="failed", detail=error_detail))
        else:
            results.append(
                _leg_result(
                    leg,
                    index=index,
                    status="failed",
                    detail="Rolled back: an earlier leg failed.",
                )
            )
    return results, failure


@router.post(
    "/aircraft/{registration_or_id}/schedules",
    response_model=CreateAircraftScheduleResponse | CreateAircraftSchedulesResponse,
    summary="Create Aircraft Schedules",
    description=(
        "Create one leg (flat body) or an ordered list of legs (`legs`) on an aircraft, "
        "decoupled from claim. All legs are created first, then the move_to_top ones are "
        "reordered below the assigned block as one batch, then crew is assigned; legs that "
        "cannot be completed are rolled back (requires write scope)."
    ),
)
async def create_aircraft_schedules(
    registration_or_id: str,
    body: CreateAircraftSchedulesRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
) -> CreateAircraftScheduleResponse | CreateAircraftSchedulesResponse:
    """Create schedules on an aircraft, optionally crewed and/or moved to the top."""
    aircraft = await provider.resolve_aircraft(registration_or_id)
    if aircraft is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    async with _get_reorder_lock(request, aircraft.aircraft_id):
        try:
            results, failure = await _create_schedule_legs(
                provider, aircraft, body.effective_legs()
            )
        finally:
            cache.invalidate("upstream:v3:schedules")
            cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

    meta = ResponseMeta(
        timestamp=current_iso_timestamp(),
        request_id=get_request_id(request),
    )
    if body.legs is None:
        if failure is not None:
            raise failure
        created = results[0]
        return CreateAircraftScheduleResponse(
            data=CreateAircraftScheduleData(
                aircraft_id=aircraft.aircraft_id,
                registration=aircraft.registration,
                schedule_id=created.schedule_id or "",
                flight_type=created.flight_type if created.flight_type is not None else 1,
                is_timeless=created.is_timeless if created.is_timeless is not None else True,
                scheduled_departure_utc=created.scheduled_departure_utc,
                scheduled_arrival_utc=created.scheduled_arrival_utc,
                crew=created.crew,
                moved=created.moved,
            ),
            meta=meta,
        )

    created_count = sum(1 for leg in results if leg.status == "created")
    return CreateAircraftSchedulesResponse(
        data=CreateAircraftSchedulesData(
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            created_count=created_count,
            failed_count=len(results) - created_count,
            legs=results,
        ),
        meta=meta,
    )


async def _find_open_schedule(
    provider: FleetClaimProvider, schedule_id: str
) -> dict[str, Any] | None:
    """Find an open schedule record by ID, reading Infinite Flight directly (not the cache)."""
    for sched in await provider.list_schedules():
        if isinstance(sched, dict) and str(sched.get("id") or "") == schedule_id:
            return sched
    return None


@router.put(
    "/schedules/{schedule_id}",
    response_model=UpdateScheduleResponse,
    summary="Update Schedule",
    description=(
        "Change the times, callsign or airports of an open, uncrewed leg "
        "(Infinite Flight PUT /live/schedules/{scheduleId}; requires write scope)."
    ),
)
async def update_fleet_schedule(
    schedule_id: str,
    body: UpdateScheduleRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
) -> UpdateScheduleResponse:
    """Update an open leg; refuse crewed or in-flight legs like delete."""
    # Read once to find the owning aircraft, then take its lock and re-read:
    # a leg claimed between the two reads is seen before anything is written.
    record = await _find_open_schedule(provider, schedule_id)
    if record is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Schedule '{schedule_id}' was not found among the open organization schedules.",
        )
    aircraft_id = _extract_schedule_opt_str(record, "aircraftId", "aircraft_id")
    async with _get_reorder_lock(request, aircraft_id or schedule_id):
        record = await _find_open_schedule(provider, schedule_id)
        if record is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Schedule '{schedule_id}' was not found among the open organization schedules."
                ),
            )
        if extract_schedule_crew(record):
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    f"Schedule '{schedule_id}' has crew assigned; "
                    "update it through claim/release instead."
                ),
            )
        if normalize_schedule_status(record) in _IN_FLIGHT_SCHEDULE_STATUSES:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=f"Schedule '{schedule_id}' is in flight and cannot be updated.",
            )

        is_timeless = (
            body.is_timeless if body.is_timeless is not None else _record_is_timeless(record)
        )
        departure: datetime | None = None
        arrival: datetime | None = None
        if is_timeless:
            if body.scheduled_departure_utc is not None or body.scheduled_arrival_utc is not None:
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        "scheduled_departure_utc and scheduled_arrival_utc cannot be set "
                        "while the leg is timeless; send is_timeless: false with both times."
                    ),
                )
        else:
            departure = (
                body.scheduled_departure_utc
                if body.scheduled_departure_utc is not None
                else _schedule_time_or_none(record.get("scheduledDepartureUtc"))
            )
            arrival = (
                body.scheduled_arrival_utc
                if body.scheduled_arrival_utc is not None
                else _schedule_time_or_none(record.get("scheduledArrivalUtc"))
            )
            try:
                _require_valid_times(False, departure, arrival)
            except ValueError as exc:
                raise HTTPException(
                    status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc

        record_briefing = record.get("briefing")
        record_flight_type = record.get("flightType")
        updated = await provider.update_schedule(
            schedule_id,
            callsign=body.callsign,
            origin_icao=body.origin_icao,
            destination_icao=body.destination_icao,
            flight_type=(
                body.flight_type
                if body.flight_type is not None
                else (
                    record_flight_type
                    if isinstance(record_flight_type, int)
                    and not isinstance(record_flight_type, bool)
                    else 1
                )
            ),
            is_timeless=is_timeless,
            briefing=body.briefing
            if body.briefing is not None
            else (record_briefing if isinstance(record_briefing, str) else None),
            scheduled_departure_utc=departure,
            scheduled_arrival_utc=arrival,
            flight_plan=_existing_flight_plan(record),
        )
        cache.invalidate("upstream:v3:schedules")
        cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

    return UpdateScheduleResponse(
        data=UpdateScheduleData(
            schedule_id=str(updated.get("id") or schedule_id),
            aircraft_id=_extract_schedule_opt_str(updated, "aircraftId", "aircraft_id"),
            callsign=_extract_schedule_opt_str(updated, "callsign"),
            origin_icao=_extract_schedule_opt_str(updated, "originIcao", "origin_icao", "origin"),
            destination_icao=_extract_schedule_opt_str(
                updated, "destinationIcao", "destination_icao", "destination"
            ),
            flight_type=(
                int(updated["flightType"])
                if isinstance(updated.get("flightType"), int)
                and not isinstance(updated.get("flightType"), bool)
                else None
            ),
            is_timeless=(
                bool(updated["isTimeless"]) if isinstance(updated.get("isTimeless"), bool) else None
            ),
            scheduled_departure_utc=_schedule_time_or_none(updated.get("scheduledDepartureUtc")),
            scheduled_arrival_utc=_schedule_time_or_none(updated.get("scheduledArrivalUtc")),
            status=normalize_schedule_status(updated),
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.delete(
    "/schedules/{schedule_id}",
    response_model=DeleteScheduleResponse,
    summary="Delete Schedule",
    description=(
        "Delete an open schedule from Infinite Flight. Crewed or in-flight legs are "
        "refused unless force=true, which requires admin scope (requires write scope)."
    ),
)
async def delete_fleet_schedule(
    schedule_id: str,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
    force: Annotated[
        bool,
        Query(description="Delete even a crewed or in-flight leg (requires admin scope)"),
    ] = False,
) -> DeleteScheduleResponse:
    """Delete a schedule, refusing crewed or in-flight legs without force."""
    if force and not caller.is_admin:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Admin scope is required to force-delete a crewed or in-flight schedule.",
        )

    # Read once to find the owning aircraft, then take its lock and re-read:
    # a leg claimed between the two reads is refused before anything is deleted.
    record = await _find_open_schedule(provider, schedule_id)
    if record is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Schedule '{schedule_id}' was not found among the open organization schedules.",
        )
    aircraft_id = _extract_schedule_opt_str(record, "aircraftId", "aircraft_id")
    async with _get_reorder_lock(request, aircraft_id or schedule_id):
        record = await _find_open_schedule(provider, schedule_id)
        if record is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Schedule '{schedule_id}' was not found among the open organization schedules."
                ),
            )
        if extract_schedule_crew(record):
            if not force:
                raise HTTPException(
                    status_code=http_status.HTTP_409_CONFLICT,
                    detail=(
                        f"Schedule '{schedule_id}' has crew assigned; "
                        "pass force=true (admin scope) to delete it anyway."
                    ),
                )
        elif normalize_schedule_status(record) in _IN_FLIGHT_SCHEDULE_STATUSES and not force:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    f"Schedule '{schedule_id}' is in flight; "
                    "pass force=true (admin scope) to delete it anyway."
                ),
            )

        deleted = await provider.delete_schedule(schedule_id)
        if not deleted:
            raise HTTPException(
                status_code=http_status.HTTP_502_BAD_GATEWAY,
                detail="Infinite Flight did not delete the schedule.",
            )
        cache.invalidate("upstream:v3:schedules")
        cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

        return DeleteScheduleResponse(
            data=DeleteScheduleData(
                schedule_id=schedule_id,
                aircraft_id=_extract_schedule_opt_str(record, "aircraftId", "aircraft_id"),
                deleted=True,
            ),
            meta=ResponseMeta(
                timestamp=current_iso_timestamp(),
                request_id=get_request_id(request),
            ),
        )


@router.post(
    "/aircraft/{registration_or_id}/release",
    response_model=ReleaseAircraftResponse,
    summary="Release Organization Aircraft",
    description="Remove crew assignment from an IF v3 schedule (requires write scope).",
)
async def release_aircraft(
    registration_or_id: str,
    body: ReleaseAircraftRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)],
    settings: Annotated[Settings, Depends(get_settings)],
    monitors: Annotated[MonitorsRepository, Depends(get_monitors_repository)],
) -> ReleaseAircraftResponse:
    """Release an active aircraft claim by removing the crew assignment from IF v3."""
    aircraft = await provider.resolve_aircraft(registration_or_id)
    if aircraft is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    schedule_id, crew_ids = await _resolve_aircraft_schedule_crew(
        provider, aircraft, body.schedule_id
    )
    if not schedule_id:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"Aircraft '{aircraft.registration}' has no active schedule to release.",
        )

    if not crew_ids:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=f"Schedule '{schedule_id}' has no assigned pilot to release.",
        )
    if body.pilot_if_user_id is not None:
        if body.pilot_if_user_id not in crew_ids:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    f"Pilot '{body.pilot_if_user_id}' is not assigned to schedule '{schedule_id}'."
                ),
            )
        pilot_id = body.pilot_if_user_id
    else:
        pilot_id = next(iter(crew_ids))

    await provider.remove_crew(schedule_id, pilot_id)
    cache.invalidate("upstream:v3:schedules")
    cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)

    if settings.monitor_enabled and crew_ids == {pilot_id}:
        with _keep_going("release", schedule_id):
            await monitors.move(schedule_id, MonitorLifecycle.UNASSIGNED, allowed=OPEN)

    return ReleaseAircraftResponse(
        success=True,
        data=ReleaseAircraftData(
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            released_schedule_id=schedule_id,
            status="AVAILABLE",
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.get(
    "/events",
    response_model=FleetEventsResponse,
    summary="Fleet State-Transition Events",
    description="Return newest-first state-transition events detected across fleet polling cycles.",
)
async def get_fleet_events(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
    since: Annotated[
        datetime | None,
        Query(description="ISO-8601 UTC timestamp; returns events strictly after this timestamp"),
    ] = None,
    event_type: Annotated[
        FleetEventType | None,
        Query(description="Filter by TAKEOFF, LANDING, STOPPED, STOPPED_TOD, or RESUMED"),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=500, description="Maximum number of events returned (1-500)"),
    ] = 100,
) -> FleetEventsResponse:
    """Return recorded fleet state-transition events ordered newest-first."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    tracked_fetcher = wrap_tracked_fetcher(request, fleet_fetcher)
    _get_fleet_warmer(request, clock).record_activity(
        cache=cache,
        fetcher=tracked_fetcher,
        ttl=ttl,
    )
    tracker = _get_fleet_event_tracker(request)
    events = tracker.query(since=since, event_type=event_type, limit=limit)
    return FleetEventsResponse(
        success=True,
        data=FleetEventsData(count=len(events), events=events),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


class FleetSchedulesProvider(Protocol):
    """Provider interface for fetching organization schedules and roster."""

    async def list_schedules(self, *, strict: bool = False) -> list[dict[str, Any]]: ...

    async def list_roster(self) -> list[dict[str, Any]]: ...


class _DefaultFleetSchedulesProvider:
    """Default IFLiveClient-backed provider for organization schedules and roster."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        server_token_provider: ServerTokenProvider | None = None,
        cooldowns: dict[int, float] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._server_token_provider = server_token_provider
        self._cooldowns = cooldowns

    async def _run_with_client(
        self,
        fn: Callable[[IFLiveClient], Awaitable[list[dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        await self._db.connect()
        tokens_model = IFLiveTokensModel(self._db)
        token_manager = TokenManager(
            tokens_model,
            client_id=self._settings.if_client_id,
            client_secret=(
                self._settings.if_client_secret.get_secret_value()
                if self._settings.if_client_secret is not None
                else None
            ),
            auth_base_url=self._settings.if_auth_base_url,
            cooldowns=self._cooldowns,
        )
        async with IFLiveClient(
            token_manager,
            organization_id=self._settings.if_organization_id,
            server_token_provider=self._server_token_provider,
        ) as if_client:
            return await fn(if_client)

    async def list_schedules(self, *, strict: bool = False) -> list[dict[str, Any]]:
        return await self._run_with_client(
            lambda client: client.list_organization_schedules(strict=strict)
        )

    async def list_roster(self) -> list[dict[str, Any]]:
        return await self._run_with_client(lambda client: client.list_organization_aircraft())


def get_fleet_schedules_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> FleetSchedulesProvider:
    """FastAPI dependency returning the organization schedules/roster provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    server_token_provider = get_server_token_provider(request, settings)
    return _DefaultFleetSchedulesProvider(
        settings=settings,
        db=db,
        server_token_provider=server_token_provider,
        cooldowns=cooldowns,
    )


def _extract_schedule_opt_str(record: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _extract_schedule_opt_datetime(record: dict[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        val = record.get(key)
        if val is None:
            continue
        try:
            return normalize_utc_datetime(val)
        except (TypeError, ValueError):
            continue
    return None


def build_organization_schedule_items(
    schedules_list: list[dict[str, Any]],
    roster_list: list[dict[str, Any]],
    *,
    aircraft_id_filter: str | None = None,
    unassigned_only: bool = False,
    include_inactive: bool = False,
) -> list[OrganizationScheduleItem]:
    """Normalize and filter raw IF v3 schedules with resolved airframe registrations."""
    reg_by_id: dict[str, str] = {}
    for ac in roster_list:
        if not isinstance(ac, dict):
            continue
        ac_id = _extract_schedule_opt_str(ac, "id", "aircraft_id")
        reg = _extract_schedule_opt_str(ac, "registration")
        if ac_id and reg:
            reg_by_id[ac_id] = reg

    items: list[OrganizationScheduleItem] = []
    for sched in schedules_list:
        if not isinstance(sched, dict):
            continue
        callsign = _extract_schedule_opt_str(sched, "callsign")
        if not callsign:
            continue

        ac_id = _extract_schedule_opt_str(sched, "aircraftId", "aircraft_id")
        if aircraft_id_filter is not None and (
            ac_id is None or ac_id.lower() != aircraft_id_filter.lower()
        ):
            continue

        normalized_status = normalize_schedule_status(sched)
        if not include_inactive and is_inactive_schedule_status(normalized_status):
            continue

        crew = extract_schedule_crew(sched)
        is_assigned = bool(crew)
        if unassigned_only and is_assigned:
            continue

        raw_seq = sched.get("sequence")
        sequence = (
            int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        )

        scheduled_departure = _schedule_time_or_none(sched.get("scheduledDepartureUtc"))
        scheduled_arrival = _schedule_time_or_none(sched.get("scheduledArrivalUtc"))
        raw_timeless = sched.get("isTimeless")
        is_timeless = (
            bool(raw_timeless)
            if isinstance(raw_timeless, bool)
            else (scheduled_departure is None and scheduled_arrival is None)
        )

        items.append(
            OrganizationScheduleItem(
                id=_extract_schedule_opt_str(sched, "id", "scheduleId"),
                aircraft_id=ac_id,
                registration=reg_by_id.get(ac_id) if ac_id else None,
                callsign=callsign,
                origin_icao=_extract_schedule_opt_str(sched, "originIcao", "origin_icao", "origin"),
                destination_icao=_extract_schedule_opt_str(
                    sched, "destinationIcao", "destination_icao", "destination"
                ),
                status=normalized_status,
                is_assigned=is_assigned,
                crew=crew,
                sequence=sequence,
                is_timeless=is_timeless,
                scheduled_departure_utc=scheduled_departure,
                scheduled_arrival_utc=scheduled_arrival,
                actual_departure_utc=_extract_schedule_opt_datetime(
                    sched, "actualDepartureUtc", "actual_departure_utc"
                ),
                actual_arrival_utc=_extract_schedule_opt_datetime(
                    sched, "actualArrivalUtc", "actual_arrival_utc"
                ),
                updated_at=_extract_schedule_opt_datetime(sched, "updatedAt", "updated_at"),
            )
        )
    items.sort(
        key=lambda item: (
            item.aircraft_id or "",
            item.sequence if item.sequence is not None else float("inf"),
        )
    )
    return items


def _resolve_aircraft_id_from_roster(
    roster_list: list[dict[str, Any]],
    registration_or_id: str,
) -> str | None:
    """Resolve an aircraft UUID from the roster by UUID or normalized registration."""
    raw_query = registration_or_id.strip()
    raw_query_lower = raw_query.lower()
    norm_reg = _normalize_reg_lookup(raw_query)
    for ac in roster_list:
        if not isinstance(ac, dict):
            continue
        ac_id = _extract_schedule_opt_str(ac, "id", "aircraft_id")
        reg = _extract_schedule_opt_str(ac, "registration")
        if ac_id and ac_id.lower() == raw_query_lower:
            return ac_id
        if reg and _normalize_reg_lookup(reg) == norm_reg:
            return ac_id
    return None


@router.get(
    "/schedules",
    response_model=FleetSchedulesResponse,
    summary="Organization Schedules",
    description="Return all upcoming organization schedules from the 60s cache with crew assignment status.",
)
async def get_fleet_schedules(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetSchedulesProvider, Depends(get_fleet_schedules_provider)],
    registration_or_id: Annotated[
        str | None,
        Query(description="Optional aircraft registration (e.g. A7-APA) or UUID filter"),
    ] = None,
    unassigned_only: Annotated[
        bool,
        Query(description="When true, return only schedules with no assigned crew"),
    ] = False,
    include_inactive: Annotated[
        bool,
        Query(description="When true, include Cancelled, Arrived, and Completed schedules"),
    ] = False,
) -> FleetSchedulesResponse:
    """Return organization schedules from the 60s upstream:v3:schedules cache."""
    schedules_res = await cache.get_or_fetch(
        "upstream:v3:schedules",
        provider.list_schedules,
        ttl=max(60.0, float(settings.cache_ttl_schedules)),
    )
    roster_res = await cache.get_or_fetch(
        "upstream:v3:roster",
        provider.list_roster,
        ttl=max(300.0, float(settings.cache_ttl_roster)),
    )

    aircraft_id_filter: str | None = None
    if registration_or_id is not None and registration_or_id.strip():
        resolved_id = _resolve_aircraft_id_from_roster(roster_res.value, registration_or_id)
        if resolved_id is None:
            return FleetSchedulesResponse(
                success=True,
                data=FleetSchedulesData(count=0, schedules=[]),
                meta=_build_meta(request, schedules_res),
            )
        aircraft_id_filter = resolved_id

    items = build_organization_schedule_items(
        schedules_res.value,
        roster_res.value,
        aircraft_id_filter=aircraft_id_filter,
        unassigned_only=unassigned_only,
        include_inactive=include_inactive,
    )
    return FleetSchedulesResponse(
        success=True,
        data=FleetSchedulesData(count=len(items), schedules=items),
        meta=_build_meta(request, schedules_res),
    )


@router.get(
    "/aircraft/{registration_or_id}/schedules",
    response_model=FleetSchedulesResponse,
    summary="Aircraft Schedules",
    description="Return all upcoming schedules for a single organization aircraft from the 60s cache.",
)
async def get_aircraft_schedules(
    registration_or_id: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FleetSchedulesProvider, Depends(get_fleet_schedules_provider)],
    unassigned_only: Annotated[
        bool,
        Query(description="When true, return only schedules with no assigned crew"),
    ] = False,
    include_inactive: Annotated[
        bool,
        Query(description="When true, include Cancelled, Arrived, and Completed schedules"),
    ] = False,
) -> FleetSchedulesResponse:
    """Return all schedules for a single organization aircraft."""
    roster_res = await cache.get_or_fetch(
        "upstream:v3:roster",
        provider.list_roster,
        ttl=max(300.0, float(settings.cache_ttl_roster)),
    )
    aircraft_id = _resolve_aircraft_id_from_roster(roster_res.value, registration_or_id)
    if aircraft_id is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    schedules_res = await cache.get_or_fetch(
        "upstream:v3:schedules",
        provider.list_schedules,
        ttl=max(60.0, float(settings.cache_ttl_schedules)),
    )
    items = build_organization_schedule_items(
        schedules_res.value,
        roster_res.value,
        aircraft_id_filter=aircraft_id,
        unassigned_only=unassigned_only,
        include_inactive=include_inactive,
    )
    return FleetSchedulesResponse(
        success=True,
        data=FleetSchedulesData(count=len(items), schedules=items),
        meta=_build_meta(request, schedules_res),
    )


class AircraftFlightsData(BaseModel):
    """Payload data for GET /api/v1/fleet/aircraft/{registration_or_id}/flights."""

    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    registration: str = Field(..., description="Airframe registration")
    count: int = Field(..., ge=0, description="Number of flight log entries returned")
    flights: list[dict[str, Any]] = Field(
        default_factory=list, description="Raw IF v3 aircraft flight log entries"
    )


class AircraftFlightsResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/aircraft/{registration_or_id}/flights."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: AircraftFlightsData = Field(..., description="Aircraft flight history payload")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


class FleetAircraftFlightsProvider(Protocol):
    """Provider interface for fetching roster and IF v3 per-aircraft flight logs."""

    async def list_roster(self) -> list[dict[str, Any]]: ...

    async def list_aircraft_flights(
        self,
        aircraft_id: str,
        *,
        page: int | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]: ...


class _DefaultFleetAircraftFlightsProvider:
    """Default IFLiveClient-backed provider for IF v3 /live/aircraft/{id}/flights."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        server_token_provider: ServerTokenProvider | None = None,
        cooldowns: dict[int, float] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._server_token_provider = server_token_provider
        self._cooldowns = cooldowns

    async def _run_with_client(
        self,
        fn: Callable[[IFLiveClient], Awaitable[list[dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        await self._db.connect()
        tokens_model = IFLiveTokensModel(self._db)
        token_manager = TokenManager(
            tokens_model,
            client_id=self._settings.if_client_id,
            client_secret=(
                self._settings.if_client_secret.get_secret_value()
                if self._settings.if_client_secret is not None
                else None
            ),
            auth_base_url=self._settings.if_auth_base_url,
            cooldowns=self._cooldowns,
        )
        async with IFLiveClient(
            token_manager,
            organization_id=self._settings.if_organization_id,
            server_token_provider=self._server_token_provider,
        ) as if_client:
            return await fn(if_client)

    async def list_roster(self) -> list[dict[str, Any]]:
        return await self._run_with_client(lambda client: client.list_organization_aircraft())

    async def list_aircraft_flights(
        self,
        aircraft_id: str,
        *,
        page: int | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self._run_with_client(
            lambda client: client.get_aircraft_flights(
                aircraft_id, page=page, page_size=page_size
            )
        )


def get_fleet_aircraft_flights_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> FleetAircraftFlightsProvider:
    """FastAPI dependency returning the aircraft flight history provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    server_token_provider = get_server_token_provider(request, settings)
    return _DefaultFleetAircraftFlightsProvider(
        settings=settings,
        db=db,
        server_token_provider=server_token_provider,
        cooldowns=cooldowns,
    )


@router.get(
    "/aircraft/{registration_or_id}/flights",
    response_model=AircraftFlightsResponse,
    summary="Aircraft Flight History",
    description=(
        "Return recent IF v3 flight logs for an organization aircraft "
        "(cached 60s, never stored in MySQL)."
    ),
)
async def get_aircraft_flights(
    registration_or_id: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[
        FleetAircraftFlightsProvider, Depends(get_fleet_aircraft_flights_provider)
    ],
    page: Annotated[int | None, Query(ge=1, description="Optional IF v3 page number")] = None,
    page_size: Annotated[
        int | None, Query(ge=1, le=100, description="Optional IF v3 page size")
    ] = None,
) -> AircraftFlightsResponse:
    """Return cached IF v3 flight log for a single organization aircraft."""
    roster_res = await cache.get_or_fetch(
        "upstream:v3:roster",
        provider.list_roster,
        ttl=max(300.0, float(settings.cache_ttl_roster)),
    )
    aircraft_id = _resolve_aircraft_id_from_roster(roster_res.value, registration_or_id)
    if aircraft_id is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )

    registration = next(
        (
            _extract_schedule_opt_str(ac, "registration")
            for ac in roster_res.value
            if isinstance(ac, dict)
            and _extract_schedule_opt_str(ac, "id", "aircraft_id") == aircraft_id
        ),
        None,
    ) or aircraft_id

    cache_key = f"upstream:v3:aircraft_flights:{aircraft_id}:{page or 'default'}:{page_size or 'default'}"

    async def _fetch_flights() -> list[dict[str, Any]]:
        return await provider.list_aircraft_flights(aircraft_id, page=page, page_size=page_size)

    # No stale fallback: flight logs may not be served from memory past their lifetime.
    flights_res = await cache.get_or_fetch(
        cache_key,
        _fetch_flights,
        ttl=60.0,
        allow_stale_on_error=False,
    )
    flights = list(flights_res.value)
    return AircraftFlightsResponse(
        success=True,
        data=AircraftFlightsData(
            aircraft_id=aircraft_id,
            registration=registration,
            count=len(flights),
            flights=flights,
        ),
        meta=_build_meta(request, flights_res),
    )
