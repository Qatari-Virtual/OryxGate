"""Live fleet REST endpoints and snapshot caching guardrails (TASK-5.1 - TASK-5.3)."""

import asyncio
import contextlib
import logging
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
from app.services.fleet_fusion import (
    FleetEvent,
    FleetEventTracker,
    FleetEventType,
    LiveFleetService,
)
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

LIVE_SNAPSHOT_CACHE_KEY = "fleet:live:snapshot"
logger = logging.getLogger("oryxgate.api.fleet")
FORCE_REFRESH_DEBOUNCE_SECONDS = 15.0
MIN_LIVE_FLIGHTS_TTL_SECONDS = 20.0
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


def _get_fleet_event_tracker(request: Request) -> FleetEventTracker:
    tracker = getattr(request.app.state, "fleet_event_tracker", None)
    if not isinstance(tracker, FleetEventTracker):
        tracker = FleetEventTracker()
        request.app.state.fleet_event_tracker = tracker
    return tracker


def _wrap_tracked_fetcher(request: Request, fleet_fetcher: FleetFetcher) -> FleetFetcher:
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


def get_fleet_fetcher(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
) -> FleetFetcher:
    """Build the default upstream live fleet fetcher using IFLiveClient and LiveFleetService."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    server_token_provider = get_server_token_provider(request, settings)

    async def _fetch_live_fleet() -> LiveFleetSnapshot:
        db = DatabaseManager(settings)
        await db.connect()
        try:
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
                        if session_name and "sessionName" not in flt and "session_name" not in flt:
                            candidate_flights.append({**flt, "sessionName": session_name})
                        else:
                            candidate_flights.append(flt)

                service = LiveFleetService()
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

                return await service.fuse_fleet(
                    aircraft_list=aircraft_list,
                    candidate_flights=candidate_flights,
                    schedules_by_aircraft=schedules_by_aircraft,
                    known_org_member_ids=known_org_member_ids,
                    v3_positions_by_aircraft=v3_positions_by_aircraft,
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
    tracked_fetcher = _wrap_tracked_fetcher(request, fleet_fetcher)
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
    clock: Annotated[Callable[[], float], Depends(get_fleet_clock)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
) -> StoppedFleetResponse:
    """Return stopped aircraft requiring pilot intervention from the live fleet snapshot."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    tracked_fetcher = _wrap_tracked_fetcher(request, fleet_fetcher)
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
    tracked_fetcher = _wrap_tracked_fetcher(request, fleet_fetcher)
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
        Query(description="Filter by TAKEOFF, LANDING, STOPPED_TOD, or RESUMED"),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=500, description="Maximum number of events returned (1-500)"),
    ] = 100,
) -> FleetEventsResponse:
    """Return recorded fleet state-transition events ordered newest-first."""
    ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
    tracked_fetcher = _wrap_tracked_fetcher(request, fleet_fetcher)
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
