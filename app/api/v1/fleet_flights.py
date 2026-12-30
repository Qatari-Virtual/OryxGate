"""Per-aircraft and whole-fleet flight log REST endpoints (GATE-12 / issue #108).

Infinite Flight's usage and data rules forbid storing or accumulating flight
history: these endpoints fetch the log only when asked, keep only the latest
response per (aircraft, page, page size) in the in-memory cache (5 minutes
minimum, 1 hour maximum), and never write it anywhere else.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Protocol, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from pydantic import BaseModel

from app.api.v1.fleet import get_app_cache, get_server_token_provider
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache, CacheLookupResult
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token
from app.models.fleet import AircraftFlightLogData, FleetFlightsData
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel, normalize_utc_datetime
from app.services.aircraft_flights import (
    DEFAULT_MAX_PAGES_PER_AIRCRAFT,
    FLEET_FLIGHTS_MAX_CONCURRENCY,
    FLEET_FLIGHTS_PAGE_SIZE,
    FLIGHT_LOG_CACHE_PREFIX,
    FlightPageFetcher,
    clamp_flight_log_ttl,
    collect_fleet_flights,
    normalize_flight_entry,
    normalize_flight_page,
)
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

logger = logging.getLogger("oryxgate.api.fleet_flights")

router = APIRouter(prefix="/fleet", tags=["Fleet"])

ROSTER_CACHE_KEY = "upstream:v3:roster"
MIN_ROSTER_TTL_SECONDS = 300.0

_RunT = TypeVar("_RunT")


class AircraftFlightsProvider(Protocol):
    """Provider interface for the roster and per-aircraft IF v3 flight log pages."""

    async def list_roster(self) -> list[dict[str, Any]]: ...

    async def get_aircraft_flights(
        self, aircraft_id: str, *, page: int = 1, page_size: int = FLEET_FLIGHTS_PAGE_SIZE
    ) -> dict[str, Any]: ...


class _DefaultAircraftFlightsProvider:
    """Default IFLiveClient-backed flight log provider using rotating admin tokens."""

    def __init__(
        self,
        *,
        settings: Settings,
        server_token_provider: ServerTokenProvider | None = None,
        cooldowns: dict[int, float] | None = None,
        rotation: dict[str, int] | None = None,
    ) -> None:
        self._settings = settings
        self._server_token_provider = server_token_provider
        self._cooldowns = cooldowns
        self._rotation = rotation

    async def _run_with_client(
        self,
        fn: Callable[[IFLiveClient], Awaitable[_RunT]],
    ) -> _RunT:
        db = DatabaseManager(self._settings)
        await db.connect()
        try:
            tokens_model = IFLiveTokensModel(db)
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
                rotation=self._rotation,
            )
            async with IFLiveClient(
                token_manager,
                organization_id=self._settings.if_organization_id,
                server_token_provider=self._server_token_provider,
            ) as if_client:
                return await fn(if_client)
        finally:
            await db.close()

    async def list_roster(self) -> list[dict[str, Any]]:
        async def _op(if_client: IFLiveClient) -> list[dict[str, Any]]:
            return await if_client.list_organization_aircraft()

        return await self._run_with_client(_op)

    async def get_aircraft_flights(
        self, aircraft_id: str, *, page: int = 1, page_size: int = FLEET_FLIGHTS_PAGE_SIZE
    ) -> dict[str, Any]:
        async def _op(if_client: IFLiveClient) -> dict[str, Any]:
            return await if_client.get_aircraft_flights(aircraft_id, page=page, page_size=page_size)

        return await self._run_with_client(_op)


def get_aircraft_flights_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AircraftFlightsProvider:
    """FastAPI dependency returning the IF v3 flight log provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    rotation: dict[str, int] | None = getattr(request.app.state, "if_flight_log_rotation", None)
    if rotation is None:
        rotation = {}
        request.app.state.if_flight_log_rotation = rotation
    server_token_provider = get_server_token_provider(request, settings)
    return _DefaultAircraftFlightsProvider(
        settings=settings,
        server_token_provider=server_token_provider,
        cooldowns=cooldowns,
        rotation=rotation,
    )


class AircraftFlightLogResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/aircraft/{id}/flights."""

    success: bool = True
    data: AircraftFlightLogData
    meta: ResponseMeta


class FleetFlightsResponse(BaseModel):
    """Standard response envelope for GET /api/v1/fleet/flights."""

    success: bool = True
    data: FleetFlightsData
    meta: ResponseMeta


def _build_meta(request: Request, lookup: CacheLookupResult[Any]) -> ResponseMeta:
    return ResponseMeta(
        cached=lookup.status in ("hit", "stale"),
        cache_age_seconds=round(lookup.age_seconds, 3),
        timestamp=current_iso_timestamp(),
        request_id=get_request_id(request),
    )


def _normalize_reg_lookup(value: str) -> str:
    return value.strip().replace("-", "").replace(" ", "").upper()


def _resolve_roster_aircraft(
    roster_list: list[dict[str, Any]],
    registration_or_id: str,
) -> tuple[str, str | None] | None:
    """Resolve (aircraft_id, registration) by UUID or normalized registration."""
    raw_query = registration_or_id.strip()
    raw_query_lower = raw_query.lower()
    norm_reg = _normalize_reg_lookup(raw_query)
    for ac in roster_list:
        if not isinstance(ac, dict):
            continue
        ac_id = str(ac.get("id") or ac.get("aircraft_id") or "").strip()
        reg = str(ac.get("registration") or "").strip() or None
        if ac_id and ac_id.lower() == raw_query_lower:
            return ac_id, reg
        if reg and _normalize_reg_lookup(reg) == norm_reg:
            return ac_id, reg
    return None


def _flight_log_cache_key(aircraft_id: str, page: int, page_size: int) -> str:
    return f"{FLIGHT_LOG_CACHE_PREFIX}{aircraft_id}:p{page}:s{page_size}"


def _make_page_fetcher(
    cache: AsyncTTLCache,
    provider: AircraftFlightsProvider,
    *,
    page_size: int,
    ttl: float,
) -> FlightPageFetcher:
    """Build the shared, cache-backed per-(aircraft, page) flight log fetcher."""

    async def _fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
        return await cache.get_or_fetch(
            _flight_log_cache_key(aircraft_id, page, page_size),
            lambda: provider.get_aircraft_flights(aircraft_id, page=page, page_size=page_size),
            ttl=ttl,
            # A stale page could be older than the data rules allow.
            allow_stale_on_error=False,
        )

    return _fetch_page


def _fetched_at_from_age(age_seconds: float) -> datetime:
    """Convert a cache entry age into the wall-clock time the data was fetched."""
    return datetime.now(UTC) - timedelta(seconds=max(0.0, age_seconds))


async def _cached_roster(
    cache: AsyncTTLCache,
    provider: AircraftFlightsProvider,
    settings: Settings,
) -> CacheLookupResult[list[dict[str, Any]]]:
    return await cache.get_or_fetch(
        ROSTER_CACHE_KEY,
        provider.list_roster,
        ttl=max(MIN_ROSTER_TTL_SECONDS, float(settings.cache_ttl_roster)),
    )


@router.get(
    "/aircraft/{registration_or_id}/flights",
    response_model=AircraftFlightLogResponse,
    summary="Aircraft Flight Log",
    description=(
        "Return one aircraft's Infinite Flight flight log, newest first, with crew "
        "and per-pilot flight times (on demand; in-memory cache only, 5-60 minutes)."
    ),
)
async def get_aircraft_flight_log(
    registration_or_id: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[AircraftFlightsProvider, Depends(get_aircraft_flights_provider)],
    page: Annotated[int, Query(ge=1, description="One-based page number of the log")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="Flights per page (1-100)")] = 25,
) -> AircraftFlightLogResponse:
    """Serve one aircraft's flight log page from the shared in-memory cache."""
    ttl = clamp_flight_log_ttl(float(settings.cache_ttl_flight_log))
    roster_res = await _cached_roster(cache, provider, settings)

    resolved = _resolve_roster_aircraft(roster_res.value, registration_or_id)
    if resolved is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Aircraft '{registration_or_id}' was not found in the organization fleet.",
        )
    aircraft_id, registration = resolved

    fetch_page = _make_page_fetcher(cache, provider, page_size=page_size, ttl=ttl)
    lookup = await fetch_page(aircraft_id, page)
    page_data = normalize_flight_page(lookup.value)
    flights = [
        normalize_flight_entry(item, registration=registration) for item in page_data["items"]
    ]

    return AircraftFlightLogResponse(
        success=True,
        data=AircraftFlightLogData(
            aircraft_id=aircraft_id,
            registration=registration,
            page=page,
            page_size=page_size,
            total_count=page_data["total_count"],
            total_pages=page_data["total_pages"],
            count=len(flights),
            fetched_at=_fetched_at_from_age(lookup.age_seconds),
            flights=flights,
        ),
        meta=_build_meta(request, lookup),
    )


@router.get(
    "/flights",
    response_model=FleetFlightsResponse,
    summary="Whole-Fleet Flights Since",
    description=(
        "Return every roster aircraft's flights that departed at or after `since`, "
        "grouped per aircraft, on demand. Aircraft that could not be read are "
        "reported in missing_aircraft with complete=false so the caller can retry."
    ),
)
async def get_fleet_flights(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[AircraftFlightsProvider, Depends(get_aircraft_flights_provider)],
    since: Annotated[
        datetime,
        Query(
            description=(
                "ISO-8601 UTC timestamp; flights departing at or after this are "
                "returned (naive timestamps are read as UTC)"
            )
        ),
    ],
) -> FleetFlightsResponse:
    """Sweep the whole fleet's flight logs newest first, stopping at `since`."""
    ttl = clamp_flight_log_ttl(float(settings.cache_ttl_flight_log))
    since_utc = normalize_utc_datetime(since)
    roster_res = await _cached_roster(cache, provider, settings)

    fetch_page = _make_page_fetcher(cache, provider, page_size=FLEET_FLIGHTS_PAGE_SIZE, ttl=ttl)
    collection = await collect_fleet_flights(
        roster_res.value,
        fetch_page,
        since=since_utc,
        max_pages=DEFAULT_MAX_PAGES_PER_AIRCRAFT,
        concurrency=FLEET_FLIGHTS_MAX_CONCURRENCY,
    )

    return FleetFlightsResponse(
        success=True,
        data=FleetFlightsData(
            since=since_utc,
            complete=not collection.missing,
            count=sum(item.count for item in collection.aircraft),
            oldest_fetched_at=collection.oldest_fetched_at,
            aircraft=collection.aircraft,
            missing_aircraft=collection.missing,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )
